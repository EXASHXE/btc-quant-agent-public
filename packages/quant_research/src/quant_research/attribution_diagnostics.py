"""Offline B2 attribution & mechanism diagnostic report (Trend, Sweep, Squeeze; non-promotional)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
from math import ceil

from ._common import (
    DAY,
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    exact,
    jsonable,
    timestamp,
)
from .metrics import _cashflows, mean, percentile, ratio, sharpe_profile
from .multi_horizon_replay import (
    MultiHorizonReplayResult,
    aggregate_funding_reconciliation,
    reconcile_trade_funding,
)
from .records import LookaheadError, OpenInterest
from .simple_baseline import ZERO_R_REFERENCE_ID, zero_r_reference_summary
from .simulator import SimulationResult, Trade

ATTRIBUTION_REPORT_SCHEMA = "QUANT_RESEARCH_B2_ATTRIBUTION_DIAGNOSTIC_V1"
DEFAULT_MIN_TRADES_FOR_CONCLUSION = 20
DEFAULT_MAX_CENSORED_FRACTION = D("0.25")
DEFAULT_SIGNAL_OVERLAP_WINDOW_MS = 4 * HOUR

# Canonical mechanism and stratum identifiers.
MECHANISM_TREND = "TREND"
MECHANISM_SWEEP = "SWEEP"
MECHANISM_SQUEEZE = "SQUEEZE"
MECHANISM_OTHER = "OTHER"

TREND_STRATA = (
    "OVERLAP_WITH_B2_SAME_DIR",
    "OVERLAP_WITH_B2_OPPOSING_DIR",
    "EXCLUSIVE_OF_B2",
)

SWEEP_STRATA = (
    "PURE_RANGE",
    "TREND_BG_LOCAL_RANGE",
    "OPPOSING_RECLAIM",
    "UNCLASSIFIED_SWEEP",
)

SQUEEZE_OI_BUCKETS = (
    "OI_SURGE",
    "OI_NEUTRAL",
    "OI_FLUSH",
    "OI_UNAVAILABLE_INCONCLUSIVE",
)


@dataclass(frozen=True, slots=True)
class TrailingOiChangeDiagnostic:
    """Strictly causal trailing-only standardized OI-change diagnostic at decision_ms."""

    decision_ms: int
    status: str
    reason: str | None
    bucket: str
    current_oi_change: Decimal | None
    trailing_mean: Decimal | None
    trailing_std: Decimal | None
    z_score: Decimal | None
    trailing_observations: int
    latest_oi_available_ms: int | None


DEFAULT_OI_SURGE_THRESHOLD = D("1.0")
DEFAULT_OI_FLUSH_THRESHOLD = D("-1.0")


@exact
def compute_trailing_oi_change_zscore(
    oi_series: Sequence[OpenInterest],
    decision_ms: int,
    *,
    change_steps: int = 1,
    trailing_window: int = 20,
    min_history: int = 5,
    expected_step_ms: int | None = FRAMES["5m"],
    surge_threshold: Decimal = DEFAULT_OI_SURGE_THRESHOLD,
    flush_threshold: Decimal = DEFAULT_OI_FLUSH_THRESHOLD,
    strict_causal: bool = False,
) -> TrailingOiChangeDiagnostic:
    """Compute strictly trailing-only standardized relative OI change up to decision_ms."""
    timestamp(decision_ms)
    if (
        type(change_steps) is not int
        or change_steps < 1
        or type(trailing_window) is not int
        or trailing_window < 2
        or type(min_history) is not int
        or min_history < 2
    ):
        raise ResearchError("Invalid trailing OI diagnostic window parameters")
    surge_threshold = decimal(surge_threshold)
    flush_threshold = decimal(flush_threshold)
    if flush_threshold >= surge_threshold:
        raise ResearchError("flush_threshold must be strictly less than surge_threshold")

    def inconclusive(reason: str, obs: int = 0, latest_ms: int | None = None):
        return TrailingOiChangeDiagnostic(
            decision_ms=decision_ms,
            status="INCONCLUSIVE",
            reason=reason,
            bucket="OI_UNAVAILABLE_INCONCLUSIVE",
            current_oi_change=None,
            trailing_mean=None,
            trailing_std=None,
            z_score=None,
            trailing_observations=obs,
            latest_oi_available_ms=latest_ms,
        )

    visible: list[OpenInterest] = []
    previous_ms = -1
    for row in oi_series:
        if row.available_ms > decision_ms:
            if strict_causal:
                raise LookaheadError(
                    f"OI observation at {row.available_ms} exceeds decision cutoff {decision_ms}"
                )
            continue
        if row.available_ms <= previous_ms:
            raise ResearchError("OI observations must be strictly chronological")
        previous_ms = row.available_ms
        visible.append(row)

    if not visible:
        return inconclusive("MISSING_OI_HISTORY", 0, None)

    latest_ms = visible[-1].available_ms
    needed_rows = change_steps + trailing_window + 1
    tail = visible[-needed_rows:]
    if len(tail) < change_steps + min_history + 1:
        return inconclusive("INSUFFICIENT_OI_HISTORY", max(0, len(tail) - change_steps - 1), latest_ms)

    if expected_step_ms is not None and any(
        later.create_time_ms - earlier.create_time_ms > expected_step_ms
        for earlier, later in pairwise(tail)
    ):
        return inconclusive("OI_DATA_GAP", 0, latest_ms)

    deltas: list[Decimal] = []
    for idx in range(change_steps, len(tail)):
        base_oi = tail[idx - change_steps].sum_open_interest
        curr_oi = tail[idx].sum_open_interest
        if base_oi <= 0:
            return inconclusive("NON_POSITIVE_BASE_OI", len(deltas), latest_ms)
        deltas.append((curr_oi - base_oi) / base_oi)

    current_delta = deltas[-1]
    prior_deltas = deltas[:-1][-trailing_window:]
    if len(prior_deltas) < min_history:
        return inconclusive("INSUFFICIENT_OI_HISTORY", len(prior_deltas), latest_ms)

    trailing_mean = sum(prior_deltas, ZERO) / D(len(prior_deltas))
    sum_sq = sum(((val - trailing_mean) ** 2 for val in prior_deltas), ZERO)
    if sum_sq <= 0:
        return inconclusive("ZERO_OI_VARIANCE", len(prior_deltas), latest_ms)
    trailing_std = (sum_sq / D(len(prior_deltas) - 1)).sqrt()
    z_score = (current_delta - trailing_mean) / trailing_std

    if z_score >= surge_threshold:
        bucket = "OI_SURGE"
    elif z_score <= flush_threshold:
        bucket = "OI_FLUSH"
    else:
        bucket = "OI_NEUTRAL"

    return TrailingOiChangeDiagnostic(
        decision_ms=decision_ms,
        status="OK",
        reason=None,
        bucket=bucket,
        current_oi_change=current_delta,
        trailing_mean=trailing_mean,
        trailing_std=trailing_std,
        z_score=z_score,
        trailing_observations=len(prior_deltas),
        latest_oi_available_ms=latest_ms,
    )


@dataclass(frozen=True, slots=True)
class TradeDiagnosticContext:
    """Optional offline mechanism/stratum metadata attached to a trade or signal."""

    mechanism: str | None = None
    sweep_stratum: str | None = None
    pre_trigger_regime: str | None = None
    trigger_regime: str | None = None
    oi_diagnostic: TrailingOiChangeDiagnostic | None = None


def _unwrap_result(
    item: SimulationResult | MultiHorizonReplayResult,
) -> tuple[SimulationResult, str | None]:
    if isinstance(item, MultiHorizonReplayResult):
        return item.baseline_result, item.horizon_bucket
    if isinstance(item, SimulationResult):
        return item, None
    raise ResearchError(f"Unsupported replay result type: {type(item).__name__}")


def _merge_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    cleaned = sorted((start, end) for start, end in intervals if end > start)
    if not cleaned:
        return []
    merged = [cleaned[0]]
    for start, end in cleaned[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _trade_notional_time_exposure(trade: Trade, start_ms: int, end_ms: int) -> Decimal:
    """Compute segment-accurate notional * duration_ms accounting for partial exits."""
    remaining = trade.opened.quantity
    cursor = max(trade.opened.time_ms, start_ms)
    ref_price = trade.opened.reference_price
    accumulated = ZERO
    for row in sorted(trade.exits, key=lambda item: item.time_ms):
        seg_end = min(row.time_ms, end_ms)
        if seg_end > cursor and remaining > 0:
            accumulated += remaining * ref_price * D(seg_end - cursor)
        remaining -= row.quantity
        cursor = max(cursor, seg_end)
    return accumulated


def _realized_payoff_ratio(
    wins: Sequence[Decimal], losses: Sequence[Decimal]
) -> tuple[Decimal | None, str]:
    if not wins and not losses:
        return None, "NO_TRADES"
    if not wins:
        return None, "NO_WINS"
    if not losses:
        return None, "NO_LOSSES"
    avg_win = mean(wins)
    avg_loss = mean(losses)
    if avg_loss is None or avg_loss >= 0:
        return None, "NO_LOSSES"
    return avg_win / abs(avg_loss), "DEFINED"


def _tail_loss_stats(trade_r: Sequence[Decimal], daily_r: Sequence[Decimal]) -> dict:
    ordered = sorted(trade_r)
    if not ordered:
        return {
            "worst_trade_r": None,
            "tail_loss_p05_r": None,
            "cvar_05_r": None,
            "worst_day_r": min(daily_r) if daily_r else ZERO,
        }
    tail_count = max(1, ceil(len(ordered) * 0.05))
    return {
        "worst_trade_r": ordered[0],
        "tail_loss_p05_r": percentile(ordered, D("0.05")),
        "cvar_05_r": mean(ordered[:tail_count]),
        "worst_day_r": min(daily_r) if daily_r else ZERO,
    }


def _daily_equal_r_series(result: SimulationResult) -> tuple[list[Decimal], Decimal, Decimal]:
    """Full-calendar daily equal-R return series plus realized-cashflow max drawdown R & %."""
    cash = _cashflows(result.trades)
    equity = peak_equity = result.config.initial_equity_usdt
    current_r = peak_r = max_dd_r = max_dd_pct = ZERO
    daily_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for ms, (cash_flow, flow_r) in sorted(cash.items()):
        equity += cash_flow
        current_r += flow_r
        peak_equity = max(peak_equity, equity)
        peak_r = max(peak_r, current_r)
        if peak_equity > 0:
            max_dd_pct = max(max_dd_pct, (peak_equity - equity) / peak_equity * D(100))
        max_dd_r = max(max_dd_r, peak_r - current_r)
        daily_r[ms // DAY] += flow_r

    first_day = result.config.start_ms // DAY
    last_day = (result.config.end_ms - 1) // DAY
    series = [daily_r[day] for day in range(first_day, last_day + 1)]
    return series, max_dd_r, max_dd_pct


@exact
def summarize_strategy_performance(
    strategy_id: str,
    replay_item: SimulationResult | MultiHorizonReplayResult,
    *,
    min_trades_for_conclusion: int = DEFAULT_MIN_TRADES_FOR_CONCLUSION,
    max_censored_fraction: Decimal = DEFAULT_MAX_CENSORED_FRACTION,
) -> dict:
    """Compute full-calendar offline diagnostic performance summary without fabricating fills."""
    result, horizon_bucket = _unwrap_result(replay_item)
    trades = result.trades
    start_ms, end_ms = result.config.start_ms, result.config.end_ms
    window_ms = end_ms - start_ms
    initial_equity = result.config.initial_equity_usdt
    signals = [
        row.intent.entry
        for row in result.decisions
        if row.code == "EXECUTABLE" and row.intent is not None
    ]

    gross_r_values = [trade.gross_pnl / trade.initial_risk for trade in trades]
    net_r_values = [trade.net_r for trade in trades]
    adverse_net_r_values = [
        (
            trade.gross_pnl
            - trade.fees
            - trade.slippage
            - reconcile_trade_funding(trade).adverse_funding_debit_usdt
        )
        / trade.initial_risk
        for trade in trades
    ]
    wins = [val for val in net_r_values if val > 0]
    losses = [val for val in net_r_values if val < 0]
    payoff_ratio, payoff_status = _realized_payoff_ratio(wins, losses)

    daily_series, max_dd_r, max_dd_pct = _daily_equal_r_series(result)
    tail = _tail_loss_stats(net_r_values, daily_series)
    daily_profile = sharpe_profile(daily_series)

    entry_notional = sum((trade.opened.quantity * trade.opened.price for trade in trades), ZERO)
    exit_notional = sum(
        (row.quantity * row.price for trade in trades for row in trade.exits),
        ZERO,
    )
    total_turnover = entry_notional + exit_notional
    turnover_mult = ratio(total_turnover, initial_equity)
    annualized_turnover = (
        turnover_mult * D(365 * DAY) / D(window_ms) if turnover_mult is not None else None
    )

    by_symbol_intervals: dict[str, list[tuple[int, int]]] = defaultdict(list)
    all_intervals: list[tuple[int, int]] = []
    notional_time_sum = ZERO
    durations_hours = []
    for trade in trades:
        clamped = (max(trade.opened.time_ms, start_ms), min(trade.closed_ms, end_ms))
        by_symbol_intervals[trade.intent.entry.symbol].append(clamped)
        all_intervals.append(clamped)
        notional_time_sum += _trade_notional_time_exposure(trade, start_ms, end_ms)
        durations_hours.append(D(trade.closed_ms - trade.opened.time_ms) / D(HOUR))

    symbol_active_ms = sum(
        (end - start for sym in result.symbols for start, end in _merge_intervals(by_symbol_intervals[sym])),
        0,
    )
    portfolio_active_ms = sum((end - start for start, end in _merge_intervals(all_intervals)), 0)
    pos_active_frac = D(symbol_active_ms) / D(len(result.symbols) * window_ms)
    port_active_frac = D(portfolio_active_ms) / D(window_ms)
    notional_time_exposure = notional_time_sum / (initial_equity * D(window_ms))

    funding_rec = aggregate_funding_reconciliation(trades)
    gross_pnl = sum((trade.gross_pnl for trade in trades), ZERO)
    net_pnl = sum((trade.net_pnl for trade in trades), ZERO)
    fees = sum((trade.fees for trade in trades), ZERO)
    slippage = sum((trade.slippage for trade in trades), ZERO)

    window_end_trades = [trade for trade in trades if trade.exits[-1].reason == "WINDOW_END"]
    uncensored_r = [trade.net_r for trade in trades if trade.exits[-1].reason != "WINDOW_END"]
    censored_trade_fraction = ratio(D(len(window_end_trades)), len(trades))

    inconclusive_reasons: list[str] = []
    if len(trades) < min_trades_for_conclusion:
        inconclusive_reasons.append("INSUFFICIENT_SAMPLE")
    if censored_trade_fraction is not None and censored_trade_fraction > max_censored_fraction:
        inconclusive_reasons.append("WINDOW_END_CENSORING_EXCEEDS_THRESHOLD")
    if (
        result.censored_entry_count > 0
        and len(signals) > 0
        and D(result.censored_entry_count) / D(len(signals)) > max_censored_fraction
    ):
        inconclusive_reasons.append("ENTRY_CENSORING_EXCEEDS_THRESHOLD")
    if result.data_gap_count > 0:
        inconclusive_reasons.append("DATA_GAP_PRESENT")

    diagnostic_status = (
        "INCONCLUSIVE" if inconclusive_reasons else "DIAGNOSTIC_ONLY_NON_PROMOTABLE"
    )
    sorted_durations = sorted(durations_hours)
    return {
        "strategy_id": strategy_id,
        "spec_hash": result.spec_hash,
        "ledger_hash": result.ledger_hash,
        "horizon_bucket": horizon_bucket,
        "symbols": result.symbols,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "calendar_days": len(daily_series),
        "executable_signal_count": len(signals),
        "trade_count": len(trades),
        "fill_rate": ratio(D(len(trades)), len(signals)),
        "gross_expectancy_r": mean(gross_r_values),
        "net_expectancy_r": mean(net_r_values),
        "adverse_funding_net_expectancy_r": mean(adverse_net_r_values),
        "unconditional_net_expectancy_r": ratio(sum(net_r_values, ZERO), len(signals)),
        "cumulative_gross_r": sum(gross_r_values, ZERO),
        "cumulative_net_r": sum(net_r_values, ZERO),
        "cumulative_adverse_funding_net_r": sum(adverse_net_r_values, ZERO),
        "gross_pnl_usdt": gross_pnl,
        "net_pnl_usdt": net_pnl,
        "fees_usdt": fees,
        "slippage_usdt": slippage,
        "funding_reconciliation": funding_rec,
        "total_cost_drag_usdt": fees + slippage - funding_rec.signed_funding_pnl_usdt,
        "entry_notional_usdt": entry_notional,
        "exit_notional_usdt": exit_notional,
        "total_turnover_usdt": total_turnover,
        "turnover_multiple_of_equity": turnover_mult,
        "annualized_turnover_multiple": annualized_turnover,
        "position_active_time_fraction": pos_active_frac,
        "portfolio_any_active_time_fraction": port_active_frac,
        "notional_time_exposure": notional_time_exposure,
        "mean_holding_hours": mean(sorted_durations),
        "median_holding_hours": percentile(sorted_durations, D("0.50")),
        "max_drawdown_r": max_dd_r,
        "max_drawdown_percent": max_dd_pct,
        "equal_risk_daily_sharpe": (
            None
            if daily_profile["sharpe"] is None
            else daily_profile["sharpe"] * D(365).sqrt()
        ),
        **tail,
        "win_rate": ratio(D(len(wins)), len(trades)),
        "avg_win_r": mean(wins),
        "avg_loss_r": mean(losses),
        "realized_payoff_ratio": payoff_ratio,
        "realized_payoff_ratio_status": payoff_status,
        "window_end_censored_trade_count": len(window_end_trades),
        "window_end_censored_trade_fraction": censored_trade_fraction,
        "censored_entry_count": result.censored_entry_count,
        "ex_window_end_net_expectancy_r": mean(uncensored_r),
        "data_gap_count": result.data_gap_count,
        "ambiguous_intrabar_count": result.ambiguous_intrabar_count,
        "diagnostic_status": diagnostic_status,
        "inconclusive_reasons": tuple(inconclusive_reasons),
        "daily_equal_r": daily_series,
    }


def _intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return max(a_start, b_start) <= min(a_end, b_end)


def _classify_trade_overlap(
    trade: Trade,
    anchor_trades: Sequence[Trade],
    anchor_signals: Sequence,
    overlap_window_ms: int,
) -> tuple[str, bool]:
    """Return (overlap_category, overlaps_censored_anchor_trade)."""
    sym = trade.intent.entry.symbol
    sign = trade.intent.entry.sign
    t_start, t_end = trade.opened.time_ms, trade.closed_ms
    dec_ms = trade.intent.entry.decision_ms

    same_dir = False
    opposing_dir = False
    censored_partner = False

    for other in anchor_trades:
        if other.intent.entry.symbol != sym:
            continue
        if (
            _intervals_overlap(t_start, t_end, other.opened.time_ms, other.closed_ms)
            or abs(dec_ms - other.intent.entry.decision_ms) <= overlap_window_ms
        ):
            if other.intent.entry.sign == sign:
                same_dir = True
            else:
                opposing_dir = True
            if other.exits[-1].reason == "WINDOW_END":
                censored_partner = True

    if not same_dir and not opposing_dir:
        for sig in anchor_signals:
            if sig.symbol != sym:
                continue
            if abs(dec_ms - sig.decision_ms) <= overlap_window_ms or (
                t_start <= sig.decision_ms <= t_end
            ):
                if sig.sign == sign:
                    same_dir = True
                else:
                    opposing_dir = True

    if same_dir:
        return "OVERLAP_SAME_DIR", censored_partner
    if opposing_dir:
        return "OVERLAP_OPPOSING_DIR", censored_partner
    return "EXCLUSIVE", False


@exact
def _subset_trade_metrics(
    trades: Sequence[Trade],
    *,
    min_trades_for_conclusion: int,
    max_censored_fraction: Decimal,
    extra_reasons: Sequence[str] = (),
) -> dict:
    net_r = [trade.net_r for trade in trades]
    gross_r = [trade.gross_pnl / trade.initial_risk for trade in trades]
    wins = [val for val in net_r if val > 0]
    losses = [val for val in net_r if val < 0]
    payoff, payoff_status = _realized_payoff_ratio(wins, losses)
    censored_count = sum(1 for trade in trades if trade.exits[-1].reason == "WINDOW_END")
    uncensored_r = [trade.net_r for trade in trades if trade.exits[-1].reason != "WINDOW_END"]
    censored_fraction = ratio(D(censored_count), len(trades))

    reasons = list(extra_reasons)
    if len(trades) < min_trades_for_conclusion:
        reasons.append("INSUFFICIENT_SAMPLE")
    if censored_fraction is not None and censored_fraction > max_censored_fraction:
        reasons.append("CENSORED_FRACTION_EXCEEDS_THRESHOLD")
    unique_reasons = tuple(dict.fromkeys(reasons))
    return {
        "trade_count": len(trades),
        "gross_expectancy_r": mean(gross_r),
        "net_expectancy_r": mean(net_r),
        "cumulative_gross_r": sum(gross_r, ZERO),
        "cumulative_net_r": sum(net_r, ZERO),
        "win_rate": ratio(D(len(wins)), len(trades)),
        "avg_win_r": mean(wins),
        "avg_loss_r": mean(losses),
        "realized_payoff_ratio": payoff,
        "realized_payoff_ratio_status": payoff_status,
        "censored_trade_count": censored_count,
        "censored_trade_fraction": censored_fraction,
        "ex_window_end_net_expectancy_r": mean(uncensored_r),
        "status": "INCONCLUSIVE" if unique_reasons else "DIAGNOSTIC_ONLY_NON_PROMOTABLE",
        "inconclusive_reasons": unique_reasons,
    }


@exact
def _daily_correlation(series_a: Sequence[Decimal], series_b: Sequence[Decimal]) -> Decimal | None:
    if len(series_a) != len(series_b) or len(series_a) < 2:
        return None
    mean_a, mean_b = mean(series_a), mean(series_b)
    centered_a = [val - mean_a for val in series_a]
    centered_b = [val - mean_b for val in series_b]
    var_a = sum((val * val for val in centered_a), ZERO)
    var_b = sum((val * val for val in centered_b), ZERO)
    if var_a <= 0 or var_b <= 0:
        return None
    cov = sum((a * b for a, b in zip(centered_a, centered_b, strict=True)), ZERO)
    return cov / (var_a * var_b).sqrt()


@exact
def _calendar_max_drawdown_r(daily_series: Sequence[Decimal]) -> Decimal:
    equity = peak = max_dd = ZERO
    for value in daily_series:
        equity += value
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return max_dd


@exact
def compare_against_anchor(
    *,
    anchor_id: str,
    anchor_item: SimulationResult | MultiHorizonReplayResult,
    candidate_id: str,
    candidate_item: SimulationResult | MultiHorizonReplayResult,
    signal_overlap_window_ms: int = DEFAULT_SIGNAL_OVERLAP_WINDOW_MS,
    min_trades_for_conclusion: int = DEFAULT_MIN_TRADES_FOR_CONCLUSION,
    max_censored_fraction: Decimal = DEFAULT_MAX_CENSORED_FRACTION,
) -> dict:
    """Compare candidate vs anchor on overlap, exclusive opportunities, full-calendar contribution & censoring."""
    anchor, _ = _unwrap_result(anchor_item)
    candidate, _ = _unwrap_result(candidate_item)
    if (anchor.config.start_ms, anchor.config.end_ms) != (
        candidate.config.start_ms,
        candidate.config.end_ms,
    ):
        raise ResearchError("Anchor and candidate must share the exact same evaluation calendar window")

    anchor_signals = [
        row.intent.entry
        for row in anchor.decisions
        if row.code == "EXECUTABLE" and row.intent is not None
    ]
    candidate_signals = [
        row.intent.entry
        for row in candidate.decisions
        if row.code == "EXECUTABLE" and row.intent is not None
    ]

    # Signal-level overlap (same symbol & within signal_overlap_window_ms).
    signal_overlap_same = 0
    signal_overlap_opposing = 0
    candidate_exclusive_signals = 0
    matched_anchor_signal_indices: set[int] = set()
    for c_sig in candidate_signals:
        matched_same = False
        matched_opp = False
        for idx, a_sig in enumerate(anchor_signals):
            if (
                a_sig.symbol == c_sig.symbol
                and abs(c_sig.decision_ms - a_sig.decision_ms) <= signal_overlap_window_ms
            ):
                matched_anchor_signal_indices.add(idx)
                if a_sig.sign == c_sig.sign:
                    matched_same = True
                else:
                    matched_opp = True
        if matched_same:
            signal_overlap_same += 1
        elif matched_opp:
            signal_overlap_opposing += 1
        else:
            candidate_exclusive_signals += 1
    anchor_exclusive_signals = len(anchor_signals) - len(matched_anchor_signal_indices)

    # Trade-level overlap vs exclusive classification (preserving censored-pair tracking).
    cand_overlap_same: list[Trade] = []
    cand_overlap_opp: list[Trade] = []
    cand_exclusive: list[Trade] = []
    censored_pair_count = 0
    for trade in candidate.trades:
        category, anchor_censored = _classify_trade_overlap(
            trade, anchor.trades, anchor_signals, signal_overlap_window_ms
        )
        trade_censored = trade.exits[-1].reason == "WINDOW_END"
        if category == "OVERLAP_SAME_DIR":
            cand_overlap_same.append(trade)
            if trade_censored or anchor_censored:
                censored_pair_count += 1
        elif category == "OVERLAP_OPPOSING_DIR":
            cand_overlap_opp.append(trade)
            if trade_censored or anchor_censored:
                censored_pair_count += 1
        else:
            cand_exclusive.append(trade)

    anchor_overlap_trades: list[Trade] = []
    anchor_exclusive_trades: list[Trade] = []
    for trade in anchor.trades:
        category, _ = _classify_trade_overlap(
            trade, candidate.trades, candidate_signals, signal_overlap_window_ms
        )
        if category == "EXCLUSIVE":
            anchor_exclusive_trades.append(trade)
        else:
            anchor_overlap_trades.append(trade)

    # Full-calendar portfolio contribution (not just overlapping fills).
    anchor_daily, anchor_dd_r, _ = _daily_equal_r_series(anchor)
    cand_daily, cand_dd_r, _ = _daily_equal_r_series(candidate)
    combined_50_50 = [
        (a + c) / D(2) for a, c in zip(anchor_daily, cand_daily, strict=True)
    ]
    combined_profile = sharpe_profile(combined_50_50)
    combined_dd_r = _calendar_max_drawdown_r(combined_50_50)
    anchor_cum_r = sum((trade.net_r for trade in anchor.trades), ZERO)
    cand_cum_r = sum((trade.net_r for trade in candidate.trades), ZERO)
    overlap_trades = cand_overlap_same + cand_overlap_opp
    overlap_contrib_r = sum((trade.net_r for trade in overlap_trades), ZERO)
    exclusive_contrib_r = sum((trade.net_r for trade in cand_exclusive), ZERO)

    pair_reasons: list[str] = []
    if len(anchor.trades) < min_trades_for_conclusion or len(candidate.trades) < min_trades_for_conclusion:
        pair_reasons.append("INSUFFICIENT_SAMPLE")
    if anchor.data_gap_count > 0 or candidate.data_gap_count > 0:
        pair_reasons.append("DATA_GAP_PRESENT")
    overlap_count = len(overlap_trades)
    if overlap_count > 0 and D(censored_pair_count) / D(overlap_count) > max_censored_fraction:
        pair_reasons.append("CENSORED_PAIR_EXCEEDS_THRESHOLD")
    total_censored_trades = sum(
        1 for trade in (*anchor.trades, *candidate.trades) if trade.exits[-1].reason == "WINDOW_END"
    )
    total_trades = len(anchor.trades) + len(candidate.trades)
    if total_trades > 0 and D(total_censored_trades) / D(total_trades) > max_censored_fraction:
        pair_reasons.append("WINDOW_END_CENSORING_EXCEEDS_THRESHOLD")
    if anchor.censored_entry_count > 0 or candidate.censored_entry_count > 0:
        total_sigs = len(anchor_signals) + len(candidate_signals)
        if (
            total_sigs > 0
            and D(anchor.censored_entry_count + candidate.censored_entry_count) / D(total_sigs)
            > max_censored_fraction
        ):
            pair_reasons.append("ENTRY_CENSORING_EXCEEDS_THRESHOLD")

    return {
        "anchor_id": anchor_id,
        "candidate_id": candidate_id,
        "signal_overlap_window_ms": signal_overlap_window_ms,
        "signal_overlap": {
            "anchor_signals": len(anchor_signals),
            "candidate_signals": len(candidate_signals),
            "candidate_overlap_same_dir": signal_overlap_same,
            "candidate_overlap_opposing_dir": signal_overlap_opposing,
            "candidate_exclusive_signals": candidate_exclusive_signals,
            "anchor_exclusive_signals": anchor_exclusive_signals,
            "candidate_overlap_fraction": ratio(
                D(signal_overlap_same + signal_overlap_opposing), len(candidate_signals)
            ),
            "candidate_exclusive_fraction": ratio(
                D(candidate_exclusive_signals), len(candidate_signals)
            ),
        },
        "trade_overlap_breakdown": {
            "candidate_overlap_same_dir": _subset_trade_metrics(
                cand_overlap_same,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
            "candidate_overlap_opposing_dir": _subset_trade_metrics(
                cand_overlap_opp,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
            "candidate_exclusive_opportunities": _subset_trade_metrics(
                cand_exclusive,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
            "anchor_overlap_trades": _subset_trade_metrics(
                anchor_overlap_trades,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
            "anchor_exclusive_opportunities": _subset_trade_metrics(
                anchor_exclusive_trades,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
        },
        "full_calendar_portfolio_contribution": {
            "calendar_days": len(anchor_daily),
            "anchor_cumulative_net_r": anchor_cum_r,
            "candidate_cumulative_net_r": cand_cum_r,
            "full_calendar_delta_cumulative_net_r": cand_cum_r - anchor_cum_r,
            "candidate_overlap_contribution_r": overlap_contrib_r,
            "candidate_exclusive_contribution_r": exclusive_contrib_r,
            "contribution_reconciliation_exact": (
                overlap_contrib_r + exclusive_contrib_r == cand_cum_r
            ),
            "combined_50_50_cumulative_net_r": sum(combined_50_50, ZERO),
            "combined_50_50_max_drawdown_r": combined_dd_r,
            "anchor_max_drawdown_r": anchor_dd_r,
            "candidate_max_drawdown_r": cand_dd_r,
            "combined_50_50_drawdown_delta_vs_anchor_r": combined_dd_r - anchor_dd_r,
            "combined_50_50_daily_sharpe": (
                None
                if combined_profile["sharpe"] is None
                else combined_profile["sharpe"] * D(365).sqrt()
            ),
            "daily_r_correlation": _daily_correlation(anchor_daily, cand_daily),
        },
        "censoring_and_status": {
            "censored_pair_count": censored_pair_count,
            "anchor_window_end_censored_trades": sum(
                1 for trade in anchor.trades if trade.exits[-1].reason == "WINDOW_END"
            ),
            "candidate_window_end_censored_trades": sum(
                1 for trade in candidate.trades if trade.exits[-1].reason == "WINDOW_END"
            ),
            "anchor_censored_entries": anchor.censored_entry_count,
            "candidate_censored_entries": candidate.censored_entry_count,
            "comparison_status": (
                "INCONCLUSIVE" if pair_reasons else "DIAGNOSTIC_ONLY_NON_PROMOTABLE"
            ),
            "inconclusive_reasons": tuple(dict.fromkeys(pair_reasons)),
            "fabricated_fills": False,
        },
    }


def classify_mechanism(trade: Trade, context: TradeDiagnosticContext | None = None) -> str:
    """Classify a trade into TREND, SWEEP, SQUEEZE, or OTHER."""
    if context is not None and context.mechanism:
        mech = context.mechanism.upper()
        if mech in {MECHANISM_TREND, MECHANISM_SWEEP, MECHANISM_SQUEEZE}:
            return mech
    family = trade.intent.entry.family.upper()
    if any(token in family for token in ("SQUEEZE", "COMPRESSION", "VOL_EXPANSION")):
        return MECHANISM_SQUEEZE
    if any(token in family for token in ("SWEEP", "SFP", "RECLAIM", "RANGE_REVERSAL")):
        return MECHANISM_SWEEP
    if any(
        token in family
        for token in ("TREND", "DONCHIAN", "BREAKOUT", "CONTINUATION", "PULLBACK", "SWING")
    ):
        return MECHANISM_TREND
    return MECHANISM_OTHER


def classify_sweep_stratum(trade: Trade, context: TradeDiagnosticContext | None = None) -> str:
    """Classify a Sweep trade into PURE_RANGE, TREND_BG_LOCAL_RANGE, or OPPOSING_RECLAIM."""
    if context is not None and context.sweep_stratum:
        tag = context.sweep_stratum.upper()
        if tag in {"PURE_RANGE", "TREND_BG_LOCAL_RANGE", "OPPOSING_RECLAIM"}:
            return tag
    family = trade.intent.entry.family.upper()
    regime = trade.intent.entry.regime.upper()
    combined = f"{family} {regime}"
    if any(token in combined for token in ("OPPOSING", "COUNTER_TREND", "RECLAIM_OPPOSING")):
        return "OPPOSING_RECLAIM"
    if any(
        token in combined
        for token in ("TREND_BG", "LOCAL_RANGE", "WITH_TREND", "PULLBACK_SWEEP", "TREND_RANGE")
    ):
        return "TREND_BG_LOCAL_RANGE"
    if any(token in combined for token in ("PURE_RANGE", "RANGE", "NEUTRAL", "CHOP")):
        return "PURE_RANGE"
    return "UNCLASSIFIED_SWEEP"


@exact
def build_mechanism_stratum_diagnostics(
    *,
    b2_result: SimulationResult,
    strategy_results: Mapping[str, SimulationResult],
    trade_contexts: Mapping[tuple[str, str], TradeDiagnosticContext] | None = None,
    oi_by_symbol: Mapping[str, Sequence[OpenInterest]] | None = None,
    signal_overlap_window_ms: int = DEFAULT_SIGNAL_OVERLAP_WINDOW_MS,
    min_trades_for_conclusion: int = DEFAULT_MIN_TRADES_FOR_CONCLUSION,
    max_censored_fraction: Decimal = DEFAULT_MAX_CENSORED_FRACTION,
) -> dict:
    """Build Trend (overlap with B2), Sweep (3 strata), and Squeeze (lineage + trailing OI) diagnostics."""
    contexts = trade_contexts or {}
    oi_map = oi_by_symbol or {}
    b2_signals = [
        row.intent.entry
        for row in b2_result.decisions
        if row.code == "EXECUTABLE" and row.intent is not None
    ]

    trend_groups: dict[str, list[Trade]] = {key: [] for key in TREND_STRATA}
    sweep_groups: dict[str, list[Trade]] = {key: [] for key in SWEEP_STRATA}
    squeeze_lineage_groups: dict[str, list[Trade]] = defaultdict(list)
    squeeze_lineage_class_groups: dict[str, list[Trade]] = {
        "REGIME_TRANSITION": [],
        "REGIME_PERSISTENT": [],
        "MISSING_PRE_TRIGGER_LINEAGE": [],
    }
    squeeze_oi_groups: dict[str, list[Trade]] = {key: [] for key in SQUEEZE_OI_BUCKETS}
    squeeze_oi_records: list[dict] = []

    for strat_id, result in sorted(strategy_results.items()):
        for trade in result.trades:
            ctx = contexts.get((strat_id, trade.intent.entry.signal_id))
            mech = classify_mechanism(trade, ctx)
            if mech == MECHANISM_TREND:
                overlap_cat, _ = _classify_trade_overlap(
                    trade, b2_result.trades, b2_signals, signal_overlap_window_ms
                )
                if overlap_cat == "OVERLAP_SAME_DIR":
                    trend_groups["OVERLAP_WITH_B2_SAME_DIR"].append(trade)
                elif overlap_cat == "OVERLAP_OPPOSING_DIR":
                    trend_groups["OVERLAP_WITH_B2_OPPOSING_DIR"].append(trade)
                else:
                    trend_groups["EXCLUSIVE_OF_B2"].append(trade)
            elif mech == MECHANISM_SWEEP:
                sweep_groups[classify_sweep_stratum(trade, ctx)].append(trade)
            elif mech == MECHANISM_SQUEEZE:
                pre_regime = ctx.pre_trigger_regime if ctx is not None else None
                trig_regime = (
                    ctx.trigger_regime
                    if ctx is not None and ctx.trigger_regime is not None
                    else trade.intent.entry.regime
                )
                if pre_regime is None:
                    lineage_key = f"UNKNOWN->{trig_regime}"
                    squeeze_lineage_class_groups["MISSING_PRE_TRIGGER_LINEAGE"].append(trade)
                else:
                    lineage_key = f"{pre_regime}->{trig_regime}"
                    if pre_regime != trig_regime:
                        squeeze_lineage_class_groups["REGIME_TRANSITION"].append(trade)
                    else:
                        squeeze_lineage_class_groups["REGIME_PERSISTENT"].append(trade)
                squeeze_lineage_groups[lineage_key].append(trade)

                oi_diag = ctx.oi_diagnostic if ctx is not None else None
                if oi_diag is None and trade.intent.entry.symbol in oi_map:
                    oi_diag = compute_trailing_oi_change_zscore(
                        oi_map[trade.intent.entry.symbol],
                        trade.intent.entry.decision_ms,
                    )
                if oi_diag is None:
                    oi_diag = TrailingOiChangeDiagnostic(
                        decision_ms=trade.intent.entry.decision_ms,
                        status="INCONCLUSIVE",
                        reason="OI_SERIES_NOT_PROVIDED",
                        bucket="OI_UNAVAILABLE_INCONCLUSIVE",
                        current_oi_change=None,
                        trailing_mean=None,
                        trailing_std=None,
                        z_score=None,
                        trailing_observations=0,
                        latest_oi_available_ms=None,
                    )
                squeeze_oi_groups[oi_diag.bucket].append(trade)
                squeeze_oi_records.append(
                    {
                        "strategy_id": strat_id,
                        "signal_id": trade.intent.entry.signal_id,
                        "symbol": trade.intent.entry.symbol,
                        "decision_ms": trade.intent.entry.decision_ms,
                        "lineage": lineage_key,
                        "oi_diagnostic": oi_diag,
                    }
                )

    return {
        "trend_overlap_with_b2": {
            stratum: _subset_trade_metrics(
                trades,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            )
            for stratum, trades in trend_groups.items()
        },
        "sweep_strata": {
            stratum: _subset_trade_metrics(
                trades,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            )
            for stratum, trades in sweep_groups.items()
        },
        "squeeze_diagnostics": {
            "regime_lineage_transitions": {
                lineage: _subset_trade_metrics(
                    trades,
                    min_trades_for_conclusion=min_trades_for_conclusion,
                    max_censored_fraction=max_censored_fraction,
                )
                for lineage, trades in sorted(squeeze_lineage_groups.items())
            },
            "regime_lineage_classes": {
                cls_name: _subset_trade_metrics(
                    trades,
                    min_trades_for_conclusion=min_trades_for_conclusion,
                    max_censored_fraction=max_censored_fraction,
                )
                for cls_name, trades in squeeze_lineage_class_groups.items()
            },
            "trailing_oi_change_buckets": {
                bucket: _subset_trade_metrics(
                    trades,
                    min_trades_for_conclusion=min_trades_for_conclusion,
                    max_censored_fraction=max_censored_fraction,
                    extra_reasons=(
                        ("OI_DIAGNOSTIC_UNAVAILABLE",)
                        if bucket == "OI_UNAVAILABLE_INCONCLUSIVE" and trades
                        else ()
                    ),
                )
                for bucket, trades in squeeze_oi_groups.items()
            },
            "trailing_oi_change_records": squeeze_oi_records,
            "oi_causality_policy": "TRAILING_ONLY_AVAILABLE_MS_LE_DECISION_MS",
        },
    }


@exact
def build_b2_attribution_report(
    *,
    b2_result: SimulationResult | MultiHorizonReplayResult,
    simple_baseline_result: SimulationResult | MultiHorizonReplayResult,
    candidates: Mapping[str, SimulationResult | MultiHorizonReplayResult] | None = None,
    trade_contexts: Mapping[tuple[str, str], TradeDiagnosticContext] | None = None,
    oi_by_symbol: Mapping[str, Sequence[OpenInterest]] | None = None,
    signal_overlap_window_ms: int = DEFAULT_SIGNAL_OVERLAP_WINDOW_MS,
    min_trades_for_conclusion: int = DEFAULT_MIN_TRADES_FOR_CONCLUSION,
    max_censored_fraction: Decimal = DEFAULT_MAX_CENSORED_FRACTION,
    b2_label: str = "FROZEN_B2",
    simple_baseline_label: str = "SIMPLE_DONCHIAN_ATR_BASELINE_V1",
) -> dict:
    """Build deterministic offline B2 attribution report comparing B2 vs Donchian+ATR vs candidates."""
    b2_sim, _ = _unwrap_result(b2_result)
    simple_sim, _ = _unwrap_result(simple_baseline_result)
    candidates = dict(candidates or {})

    if (b2_sim.config.start_ms, b2_sim.config.end_ms) != (
        simple_sim.config.start_ms,
        simple_sim.config.end_ms,
    ):
        raise ResearchError("Frozen B2 and simple baseline must share the same evaluation window")

    all_items: dict[str, SimulationResult | MultiHorizonReplayResult] = {
        b2_label: b2_result,
        simple_baseline_label: simple_baseline_result,
    }
    for name, item in sorted(candidates.items()):
        if name in all_items or name == ZERO_R_REFERENCE_ID:
            raise ResearchError(f"Duplicate or reserved strategy label: {name}")
        sim, _ = _unwrap_result(item)
        if (sim.config.start_ms, sim.config.end_ms) != (
            b2_sim.config.start_ms,
            b2_sim.config.end_ms,
        ):
            raise ResearchError(f"Candidate {name} evaluation window differs from Frozen B2")
        all_items[name] = item

    all_symbols = tuple(sorted({sym for item in all_items.values() for sym in _unwrap_result(item)[0].symbols}))
    zero_r_ref = zero_r_reference_summary(
        start_ms=b2_sim.config.start_ms,
        end_ms=b2_sim.config.end_ms,
        symbols=all_symbols,
        initial_equity_usdt=b2_sim.config.initial_equity_usdt,
    )

    summaries = {
        name: summarize_strategy_performance(
            name,
            item,
            min_trades_for_conclusion=min_trades_for_conclusion,
            max_censored_fraction=max_censored_fraction,
        )
        for name, item in all_items.items()
    }

    vs_b2 = {
        name: compare_against_anchor(
            anchor_id=b2_label,
            anchor_item=b2_result,
            candidate_id=name,
            candidate_item=item,
            signal_overlap_window_ms=signal_overlap_window_ms,
            min_trades_for_conclusion=min_trades_for_conclusion,
            max_censored_fraction=max_censored_fraction,
        )
        for name, item in all_items.items()
        if name != b2_label
    }

    vs_simple_baseline = {
        name: compare_against_anchor(
            anchor_id=simple_baseline_label,
            anchor_item=simple_baseline_result,
            candidate_id=name,
            candidate_item=item,
            signal_overlap_window_ms=signal_overlap_window_ms,
            min_trades_for_conclusion=min_trades_for_conclusion,
            max_censored_fraction=max_censored_fraction,
        )
        for name, item in candidates.items()
    }

    non_b2_sims = {
        name: _unwrap_result(item)[0] for name, item in all_items.items() if name != b2_label
    }
    mechanism_strata = build_mechanism_stratum_diagnostics(
        b2_result=b2_sim,
        strategy_results=non_b2_sims,
        trade_contexts=trade_contexts,
        oi_by_symbol=oi_by_symbol,
        signal_overlap_window_ms=signal_overlap_window_ms,
        min_trades_for_conclusion=min_trades_for_conclusion,
        max_censored_fraction=max_censored_fraction,
    )

    body = jsonable(
        {
            "schema_version": ATTRIBUTION_REPORT_SCHEMA,
            "evidence_class": "OFFLINE_DIAGNOSTIC_ONLY",
            "governance": {
                "promotion_decision": "NONE_DIAGNOSTIC_ONLY",
                "strategy_promoted": False,
                "fabricated_fills": False,
                "inconclusive_preserved": True,
                "min_trades_for_conclusion": min_trades_for_conclusion,
                "max_censored_fraction": max_censored_fraction,
            },
            "window": {
                "start_ms": b2_sim.config.start_ms,
                "end_ms": b2_sim.config.end_ms,
                "symbols": all_symbols,
            },
            "zero_r_reference": zero_r_ref,
            "strategies": summaries,
            "comparisons_vs_b2": vs_b2,
            "comparisons_vs_simple_baseline": vs_simple_baseline,
            "mechanism_strata": mechanism_strata,
        }
    )
    return {**body, "report_hash": digest(body)}


def render_attribution_markdown(report: dict) -> str:
    """Render a deterministic Markdown diagnostic summary of a B2 attribution report."""
    if report.get("schema_version") != ATTRIBUTION_REPORT_SCHEMA:
        raise ResearchError("Unsupported B2 attribution report schema")
    payload = {key: val for key, val in report.items() if key != "report_hash"}
    if report.get("report_hash") != digest(payload):
        raise ResearchError("Attribution report hash mismatch")

    lines = [
        "# QUANT B2 Attribution & Mechanism Diagnostic Report",
        "",
        f"- Report Hash: `{report['report_hash']}`",
        f"- Evidence Class: `{report['evidence_class']}`",
        f"- Promotion Decision: `{report['governance']['promotion_decision']}`",
        f"- Strategy Promoted: `{report['governance']['strategy_promoted']}`",
        f"- Fabricated Fills: `{report['governance']['fabricated_fills']}`",
        "",
        "## Strategy Full-Calendar Summary",
        "",
        "| Strategy | Trades | Gross E[R] | Net E[R] | Cum Net R | Win Rate | Payoff Ratio | Max DD R | Tail p05 R | Turnover xEq | Pos Active % | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    zero_r = report["zero_r_reference"]
    lines.append(
        f"| `{zero_r['strategy_id']}` | 0 | 0 | 0 | 0 | N/A | N/A | 0 | 0 | 0 | 0 | `{zero_r['reference_status']}` |"
    )
    for name, row in report["strategies"].items():
        lines.append(
            f"| `{name}` | {row['trade_count']} | {_fmt(row['gross_expectancy_r'])} | "
            f"{_fmt(row['net_expectancy_r'])} | {_fmt(row['cumulative_net_r'])} | "
            f"{_fmt(row['win_rate'])} | {_fmt(row['realized_payoff_ratio'])} | "
            f"{_fmt(row['max_drawdown_r'])} | {_fmt(row['tail_loss_p05_r'])} | "
            f"{_fmt(row['turnover_multiple_of_equity'])} | "
            f"{_fmt(row['position_active_time_fraction'])} | `{row['diagnostic_status']}` |"
        )

    lines += [
        "",
        "## Comparisons vs Frozen B2 (Overlap vs Exclusive & Full-Calendar Contribution)",
        "",
        "| Candidate | Overlap Trades | Exclusive Trades | Overlap Contrib R | Exclusive Contrib R | Full-Cal Delta R | 50/50 Cum R | Censored Pairs | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for name, comp in report["comparisons_vs_b2"].items():
        tb = comp["trade_overlap_breakdown"]
        fc = comp["full_calendar_portfolio_contribution"]
        cs = comp["censoring_and_status"]
        ov_count = (
            tb["candidate_overlap_same_dir"]["trade_count"]
            + tb["candidate_overlap_opposing_dir"]["trade_count"]
        )
        ex_count = tb["candidate_exclusive_opportunities"]["trade_count"]
        lines.append(
            f"| `{name}` | {ov_count} | {ex_count} | "
            f"{_fmt(fc['candidate_overlap_contribution_r'])} | "
            f"{_fmt(fc['candidate_exclusive_contribution_r'])} | "
            f"{_fmt(fc['full_calendar_delta_cumulative_net_r'])} | "
            f"{_fmt(fc['combined_50_50_cumulative_net_r'])} | "
            f"{cs['censored_pair_count']} | `{cs['comparison_status']}` |"
        )

    lines += ["", "## Mechanism Strata Breakdown", ""]
    strata = report["mechanism_strata"]
    lines.append("### Trend (Overlap with Frozen B2)")
    for key, row in strata["trend_overlap_with_b2"].items():
        lines.append(
            f"- `{key}`: trades={row['trade_count']}, net_E[R]={_fmt(row['net_expectancy_r'])}, "
            f"cum_R={_fmt(row['cumulative_net_r'])}, status=`{row['status']}`"
        )
    lines.append("")
    lines.append("### Sweep Strata")
    for key, row in strata["sweep_strata"].items():
        lines.append(
            f"- `{key}`: trades={row['trade_count']}, net_E[R]={_fmt(row['net_expectancy_r'])}, "
            f"cum_R={_fmt(row['cumulative_net_r'])}, status=`{row['status']}`"
        )
    lines.append("")
    lines.append("### Squeeze (Pre-Trigger -> Trigger Lineage & Trailing-Only OI-Change)")
    for key, row in strata["squeeze_diagnostics"]["regime_lineage_classes"].items():
        lines.append(
            f"- Lineage `{key}`: trades={row['trade_count']}, net_E[R]={_fmt(row['net_expectancy_r'])}, "
            f"status=`{row['status']}`"
        )
    for key, row in strata["squeeze_diagnostics"]["trailing_oi_change_buckets"].items():
        lines.append(
            f"- OI Bucket `{key}`: trades={row['trade_count']}, net_E[R]={_fmt(row['net_expectancy_r'])}, "
            f"status=`{row['status']}`"
        )
    lines.append("")
    return "\n".join(lines)


def _fmt(value) -> str:
    return "N/A" if value is None else str(value)
