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
from .exp0_admission import ENTRY_AXIS, EXIT_AXIS, TIME_CAP_AXIS, AdmissionTrust
from .metrics import _cashflows, mean, percentile, ratio, sharpe_profile
from .multi_horizon_replay import (
    REPLAY_FIDELITY_BAR_MODELED,
    REPLAY_FIDELITY_DISCLOSURE,
    REPLAY_QUALIFICATION_PARTITIONED,
    REPLAY_QUALIFICATION_SYNTHETIC,
    MultiHorizonReplayResult,
    SignedExp0Replay,
    aggregate_funding_reconciliation,
    reconcile_trade_funding,
    verify_exp0_replay,
)
from .records import LookaheadError, OpenInterest
from .simple_baseline import ZERO_R_REFERENCE_ID, zero_r_reference_summary
from .simulator import (
    FIXED_INITIAL_RISK,
    FIXED_NOTIONAL,
    FIXED_QUANTITY,
    SimulationResult,
    Trade,
)

ATTRIBUTION_REPORT_SCHEMA = "QUANT_RESEARCH_B2_ATTRIBUTION_DIAGNOSTIC_V1"
DEFAULT_MIN_TRADES_FOR_CONCLUSION = 20
DEFAULT_MAX_CENSORED_FRACTION = D("0.25")
DEFAULT_SIGNAL_OVERLAP_WINDOW_MS = 4 * HOUR

COMBINATION_METHODOLOGY_LABEL = "DIAGNOSTIC_EQUAL_WEIGHT_NOT_JOINT_PORTFOLIO_REPLAY"
INCOMPATIBLE_COMPARISON = "INCOMPATIBLE_COMPARISON"

EVIDENCE_VERIFIED_NO_ENTRY = "VERIFIED_NO_ENTRY"
EVIDENCE_UNAVAILABLE_OR_CENSORED = "UNAVAILABLE_OR_CENSORED_EVIDENCE"
EVIDENCE_OBSERVED_COMPLETE = "OBSERVED_TRADES_COMPLETE"
EVIDENCE_OBSERVED_PARTIALLY_CENSORED = "OBSERVED_TRADES_PARTIALLY_CENSORED"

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


@dataclass(frozen=True, slots=True)
class _UnwrappedReplay:
    result: SimulationResult
    horizon_bucket: str | None
    replay_fidelity: str
    qualification_status: str
    dataset_manifest_hash: str | None
    split_id: str | None
    partition: str | None


def _unwrap_meta(
    item: SimulationResult | MultiHorizonReplayResult,
) -> _UnwrappedReplay:
    if isinstance(item, MultiHorizonReplayResult):
        binding = item.partition_binding
        return _UnwrappedReplay(
            result=item.baseline_result,
            horizon_bucket=item.horizon_bucket,
            replay_fidelity=item.replay_fidelity,
            qualification_status=item.qualification_status,
            dataset_manifest_hash=item.dataset_manifest_hash,
            split_id=binding.split_id if binding is not None else None,
            partition=binding.partition if binding is not None else None,
        )
    if isinstance(item, SimulationResult):
        return _UnwrappedReplay(
            result=item,
            horizon_bucket=None,
            replay_fidelity=REPLAY_FIDELITY_BAR_MODELED,
            qualification_status=REPLAY_QUALIFICATION_SYNTHETIC,
            dataset_manifest_hash=None,
            split_id=None,
            partition=None,
        )
    raise ResearchError(f"Unsupported replay result type: {type(item).__name__}")


def _unwrap_result(
    item: SimulationResult | MultiHorizonReplayResult,
) -> tuple[SimulationResult, str | None]:
    meta = _unwrap_meta(item)
    return meta.result, meta.horizon_bucket


def _classify_evidence_state(result: SimulationResult, window_end_count: int) -> str:
    """Explicitly distinguish verified no-entry from unavailable or censored evidence."""
    missing_bars = sum(row.missing_bars for row in result.execution_coverage)
    has_unavailability = (
        result.data_gap_count > 0 or result.censored_entry_count > 0 or missing_bars > 0
    )
    if not result.trades:
        return EVIDENCE_UNAVAILABLE_OR_CENSORED if has_unavailability else EVIDENCE_VERIFIED_NO_ENTRY
    if window_end_count == len(result.trades):
        return EVIDENCE_UNAVAILABLE_OR_CENSORED
    if has_unavailability or window_end_count > 0:
        return EVIDENCE_OBSERVED_PARTIALLY_CENSORED
    return EVIDENCE_OBSERVED_COMPLETE


def _sizing_signature(config) -> tuple:
    if config.sizing_mode == FIXED_QUANTITY:
        return (config.sizing_mode, config.initial_equity_usdt, config.quantity)
    if config.sizing_mode == FIXED_INITIAL_RISK:
        return (config.sizing_mode, config.initial_equity_usdt, config.target_risk_usdt)
    if config.sizing_mode == FIXED_NOTIONAL:
        return (config.sizing_mode, config.initial_equity_usdt, config.target_notional_usdt)
    return (config.sizing_mode, config.initial_equity_usdt)



def _exp0_comparison(anchor_item, candidate_item, trust, overrides):
    if any(digest is not None for digest in overrides):
        return "CALLER_MANIFEST_OVERRIDE", None, None, None
    if trust is None:
        return "MISSING_EXP0_VERIFICATION_PINS", None, None, None
    try:
        anchor, candidate = (verify_exp0_replay(item, trust) for item in (anchor_item, candidate_item))
    except ResearchError:
        return "INVALID_OR_UNSIGNED_EXP0_RESULT", None, None, None

    common_fields = (
        "admission_sha256", "manifest_sha256", "plan_sha256", "tape_sha256", "scenario_sha256",
        "grid_sha256", "cutoff", "source_commit", "build_digest", "fidelity",
    )
    if any(anchor[field] != candidate[field] for field in common_fields):
        return "EXP0_COMMON_INPUT_MISMATCH", anchor, candidate, None
    axis = next((
        rule["axis"] for rule in anchor["comparisons"]
        if (rule["anchor"], rule["candidate"]) == (anchor["arm_id"], candidate["arm_id"])
    ), None)
    if axis is None:
        return "UNDECLARED_EXP0_COMPARISON", anchor, candidate, None
    a_arm, c_arm = anchor["arm"], candidate["arm"]
    if a_arm["wrapper_sha256"] != c_arm["wrapper_sha256"]:
        return "ENTRY_WRAPPER_MISMATCH", anchor, candidate, None
    if (anchor["evidence_state"] == EVIDENCE_UNAVAILABLE_OR_CENSORED
            or candidate["evidence_state"] == EVIDENCE_UNAVAILABLE_OR_CENSORED):
        return "EXP0_EVIDENCE_UNAVAILABLE", anchor, candidate, None
    if axis == ENTRY_AXIS and (
        a_arm["exit_sha256"] == c_arm["exit_sha256"]
        and anchor["max_hold_ms"] == candidate["max_hold_ms"]
    ):
        return None, anchor, candidate, axis
    if axis in (EXIT_AXIS, TIME_CAP_AXIS) and (
        a_arm["exit_sha256"] != c_arm["exit_sha256"]
        and a_arm["spec_sha256"] == c_arm["spec_sha256"]
        and anchor["receipts_sha256"] == candidate["receipts_sha256"]
        == a_arm["frozen_entry_sha256"] == c_arm["frozen_entry_sha256"]
        and (axis != TIME_CAP_AXIS or (
            anchor["time_cap_sha256"] == candidate["time_cap_sha256"]
            and anchor["max_hold_ms"] != candidate["max_hold_ms"]
        ))
    ):
        return None, anchor, candidate, axis
    return "EXP0_AXIS_EQUIVALENCE_FAILED", anchor, candidate, None


def check_comparison_compatibility(
    anchor_item: SimulationResult | MultiHorizonReplayResult,
    candidate_item: SimulationResult | MultiHorizonReplayResult,
    *,
    anchor_manifest_hash: str | None = None,
    candidate_manifest_hash: str | None = None,
    exp0_trust: AdmissionTrust | None = None,
) -> dict:
    """Verify anchor vs candidate compatibility across universe, fidelity, costs, risk, coverage & manifest."""
    if (exp0_trust is not None or isinstance(anchor_item, SignedExp0Replay)
            or isinstance(candidate_item, SignedExp0Replay)):
        reason, anchor_proof, candidate_proof, axis = _exp0_comparison(
            anchor_item, candidate_item, exp0_trust, (anchor_manifest_hash, candidate_manifest_hash),
        )
        return {
            "compatible": reason is None,
            "status": "COMPATIBLE" if reason is None else INCOMPATIBLE_COMPARISON,
            "mismatch_reasons": (reason,) if reason else (),
            "checks": {
                "verified_exp0_comparison": reason is None,
                "replay_fidelity_match": reason is None,
            },
            "anchor_profile": anchor_proof,
            "candidate_profile": candidate_proof,
            "comparison_axis": axis,
        }

    a_meta = _unwrap_meta(anchor_item)
    c_meta = _unwrap_meta(candidate_item)
    anchor, candidate = a_meta.result, c_meta.result

    a_manifest = a_meta.dataset_manifest_hash
    c_manifest = c_meta.dataset_manifest_hash
    overrides_match = (
        anchor_manifest_hash in (None, a_manifest) and candidate_manifest_hash in (None, c_manifest)
    )

    checks = {
        "window_match": (anchor.config.start_ms, anchor.config.end_ms)
        == (candidate.config.start_ms, candidate.config.end_ms),
        "symbols_match": tuple(anchor.symbols) == tuple(candidate.symbols),
        "replay_fidelity_match": a_meta.replay_fidelity == c_meta.replay_fidelity,
        "execution_scenario_match": (
            anchor.config.execution_mode,
            anchor.config.entry_delay_bars,
            anchor.config.intrabar_policy,
        )
        == (
            candidate.config.execution_mode,
            candidate.config.entry_delay_bars,
            candidate.config.intrabar_policy,
        ),
        "cost_policy_match": (
            anchor.config.costs == candidate.config.costs
            and anchor.config.funding_multiplier == candidate.config.funding_multiplier
        ),
        "risk_normalization_match": _sizing_signature(anchor.config)
        == _sizing_signature(candidate.config),
        "input_coverage_match": anchor.execution_coverage == candidate.execution_coverage,
        "manifest_identity_match": overrides_match and a_manifest == c_manifest,
        "qualification_status_match": a_meta.qualification_status == c_meta.qualification_status,
        "partition_binding_match": (a_meta.split_id, a_meta.partition)
        == (c_meta.split_id, c_meta.partition),
    }

    reason_map = (
        ("window_match", "EVALUATION_WINDOW_MISMATCH"),
        ("symbols_match", "SYMBOL_UNIVERSE_MISMATCH"),
        ("replay_fidelity_match", "REPLAY_FIDELITY_MISMATCH"),
        ("execution_scenario_match", "EXECUTION_SCENARIO_MISMATCH"),
        ("cost_policy_match", "COST_POLICY_MISMATCH"),
        ("risk_normalization_match", "RISK_NORMALIZATION_MISMATCH"),
        ("input_coverage_match", "INPUT_COVERAGE_MISMATCH"),
        ("manifest_identity_match", "DATASET_MANIFEST_MISMATCH"),
        ("qualification_status_match", "QUALIFICATION_STATUS_MISMATCH"),
        ("partition_binding_match", "PARTITION_BINDING_MISMATCH"),
    )
    mismatches = tuple(reason for key, reason in reason_map if not checks[key])
    return {
        "compatible": not mismatches,
        "status": "COMPATIBLE" if not mismatches else INCOMPATIBLE_COMPARISON,
        "mismatch_reasons": mismatches,
        "checks": checks,
        "anchor_profile": {
            "symbols": anchor.symbols,
            "replay_fidelity": a_meta.replay_fidelity,
            "qualification_status": a_meta.qualification_status,
            "dataset_manifest_hash": a_manifest,
            "execution_mode": anchor.config.execution_mode,
            "entry_delay_bars": anchor.config.entry_delay_bars,
            "sizing_mode": anchor.config.sizing_mode,
            "costs": anchor.config.costs,
        },
        "candidate_profile": {
            "symbols": candidate.symbols,
            "replay_fidelity": c_meta.replay_fidelity,
            "qualification_status": c_meta.qualification_status,
            "dataset_manifest_hash": c_manifest,
            "execution_mode": candidate.config.execution_mode,
            "entry_delay_bars": candidate.config.entry_delay_bars,
            "sizing_mode": candidate.config.sizing_mode,
            "costs": candidate.config.costs,
        },
    }


def _observed_horizon_and_exit_profile(meta: _UnwrappedReplay) -> dict:
    intents = [row.intent for row in meta.result.decisions if row.intent is not None]
    if not intents:
        intents = [trade.intent for trade in meta.result.trades]
    hold_ms = tuple(sorted({intent.exit.max_hold_ms for intent in intents}))
    return {
        "declared_horizon_bucket": meta.horizon_bucket,
        "observed_max_hold_ms": hold_ms,
        "observed_max_hold_hours": tuple(D(value) / HOUR for value in hold_ms),
    }


def _verified_horizon_assessment(reason, anchor, candidate, axis):
    if reason is not None:
        return {
            "horizon_matched": None,
            "exit_structure_matched": None,
            "horizon_confounding_status": INCOMPATIBLE_COMPARISON,
            "disclosure": reason,
            "anchor_horizon": None,
            "candidate_horizon": None,
        }
    return {
        "horizon_matched": anchor["max_hold_ms"] == candidate["max_hold_ms"],
        "exit_structure_matched": axis == ENTRY_AXIS,
        "horizon_confounding_status": (
            "COMMON_HORIZON_ENTRY_ISOLATED" if axis == ENTRY_AXIS else "COMMON_ENTRY_EXIT_ISOLATED"
        ),
        "disclosure": f"Runner proofs verify the predeclared {axis} comparison.",
        "anchor_horizon": {"declared_max_hold_ms": anchor["max_hold_ms"]},
        "candidate_horizon": {"declared_max_hold_ms": candidate["max_hold_ms"]},
    }


def assess_horizon_confounding(
    anchor_item: SimulationResult | MultiHorizonReplayResult | SignedExp0Replay,
    candidate_item: SimulationResult | MultiHorizonReplayResult | SignedExp0Replay,
    *,
    exp0_trust: AdmissionTrust | None = None,
) -> dict:
    """Grant isolation only from a verified, predeclared comparison."""
    if (exp0_trust is not None or isinstance(anchor_item, SignedExp0Replay)
            or isinstance(candidate_item, SignedExp0Replay)):
        return _verified_horizon_assessment(
            *_exp0_comparison(anchor_item, candidate_item, exp0_trust, (None, None))
        )

    anchor = _observed_horizon_and_exit_profile(_unwrap_meta(anchor_item))
    candidate = _observed_horizon_and_exit_profile(_unwrap_meta(candidate_item))
    a_holds, c_holds = (profile["observed_max_hold_ms"] for profile in (anchor, candidate))
    a_bucket, c_bucket = (profile["declared_horizon_bucket"] for profile in (anchor, candidate))
    matched = a_holds == c_holds if a_holds and c_holds else None
    if a_bucket and c_bucket and a_bucket != c_bucket:
        matched = False
    return {
        "horizon_matched": matched,
        "exit_structure_matched": None,
        "horizon_confounding_status": (
            "HORIZON_CONFOUNDED_ENTRY_AND_EXIT_MIXED" if matched is False
            else "HORIZON_UNDETERMINED_NO_INTENTS" if matched is None
            else "COMMON_HORIZON_EXIT_EQUIVALENCE_UNVERIFIED"
        ),
        "disclosure": "Verified exit contracts or frozen entry receipts are required for isolation.",
        "anchor_horizon": anchor,
        "candidate_horizon": candidate,
    }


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
    meta = _unwrap_meta(replay_item)
    result, horizon_bucket = meta.result, meta.horizon_bucket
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
    evidence_state = _classify_evidence_state(result, len(window_end_trades))
    missing_bars = sum(row.missing_bars for row in result.execution_coverage)
    sorted_durations = sorted(durations_hours)
    return {
        "strategy_id": strategy_id,
        "spec_hash": result.spec_hash,
        "ledger_hash": result.ledger_hash,
        "horizon_bucket": horizon_bucket,
        "replay_fidelity": meta.replay_fidelity,
        "observed_cost_scientific_qualification": False,
        "qualification_status": meta.qualification_status,
        "dataset_manifest_hash": meta.dataset_manifest_hash,
        "evidence_state": evidence_state,
        "missing_execution_bars": missing_bars,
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
    strict_compatibility: bool = False,
    anchor_manifest_hash: str | None = None,
    candidate_manifest_hash: str | None = None,
    exp0_trust: AdmissionTrust | None = None,
) -> dict:
    """Compare candidate vs anchor on compatibility, horizon attribution, overlap, full-calendar R & censoring."""
    compatibility = check_comparison_compatibility(
        anchor_item, candidate_item, anchor_manifest_hash=anchor_manifest_hash,
        candidate_manifest_hash=candidate_manifest_hash, exp0_trust=exp0_trust,
    )
    requires_proof = exp0_trust is not None or isinstance(
        anchor_item, SignedExp0Replay
    ) or isinstance(candidate_item, SignedExp0Replay)
    if not compatibility["compatible"] and (strict_compatibility or requires_proof):
        raise ResearchError(
            f"{INCOMPATIBLE_COMPARISON}: {', '.join(compatibility['mismatch_reasons'])}"
        )
    if strict_compatibility and not requires_proof:
        raise ResearchError(f"{INCOMPATIBLE_COMPARISON}: UNSIGNED_EXP0_RESULTS")
    if requires_proof:
        anchor_proof, candidate_proof = compatibility["anchor_profile"], compatibility["candidate_profile"]
        return {
            "anchor_id": anchor_id,
            "candidate_id": candidate_id,
            "replay_fidelity": REPLAY_FIDELITY_BAR_MODELED,
            "observed_cost_scientific_qualification": False,
            "comparison_status": "SYNTHETIC_ENGINEERING_ONLY",
            "compatibility": compatibility,
            "horizon_attribution": _verified_horizon_assessment(
                None, anchor_proof, candidate_proof, compatibility["comparison_axis"],
            ),
            "evidence_states": {
                "anchor": anchor_proof["evidence_state"],
                "candidate": candidate_proof["evidence_state"],
            },
        }
    a_meta = _unwrap_meta(anchor_item)
    c_meta = _unwrap_meta(candidate_item)
    anchor, candidate = a_meta.result, c_meta.result
    if (anchor.config.start_ms, anchor.config.end_ms) != (
        candidate.config.start_ms,
        candidate.config.end_ms,
    ):
        raise ResearchError("Anchor and candidate must share the exact same evaluation calendar window")

    horizon_attribution = assess_horizon_confounding(anchor_item, candidate_item)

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

    # Full-calendar diagnostic equal-weight combination (explicitly NOT a joint portfolio replay).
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

    anchor_window_end = sum(1 for trade in anchor.trades if trade.exits[-1].reason == "WINDOW_END")
    cand_window_end = sum(1 for trade in candidate.trades if trade.exits[-1].reason == "WINDOW_END")
    anchor_evidence_state = _classify_evidence_state(anchor, anchor_window_end)
    cand_evidence_state = _classify_evidence_state(candidate, cand_window_end)

    pair_reasons: list[str] = []
    if len(anchor.trades) < min_trades_for_conclusion or len(candidate.trades) < min_trades_for_conclusion:
        pair_reasons.append("INSUFFICIENT_SAMPLE")
    if anchor.data_gap_count > 0 or candidate.data_gap_count > 0:
        pair_reasons.append("DATA_GAP_PRESENT")
    overlap_count = len(overlap_trades)
    if overlap_count > 0 and D(censored_pair_count) / D(overlap_count) > max_censored_fraction:
        pair_reasons.append("CENSORED_PAIR_EXCEEDS_THRESHOLD")
    total_censored_trades = anchor_window_end + cand_window_end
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

    if not compatibility["compatible"]:
        comparison_status = INCOMPATIBLE_COMPARISON
    elif pair_reasons:
        comparison_status = "INCONCLUSIVE"
    else:
        comparison_status = "DIAGNOSTIC_ONLY_NON_PROMOTABLE"

    replay_fidelity = (
        a_meta.replay_fidelity
        if compatibility["checks"]["replay_fidelity_match"]
        else "MIXED_FIDELITY_INCOMPATIBLE"
    )
    return {
        "anchor_id": anchor_id,
        "candidate_id": candidate_id,
        "replay_fidelity": replay_fidelity,
        "observed_cost_scientific_qualification": False,
        "compatibility": compatibility,
        "horizon_attribution": horizon_attribution,
        "evidence_states": {
            "anchor": anchor_evidence_state,
            "candidate": cand_evidence_state,
        },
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
            "combination_methodology": COMBINATION_METHODOLOGY_LABEL,
            "valid_for_comparison": compatibility["compatible"],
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
            "anchor_window_end_censored_trades": anchor_window_end,
            "candidate_window_end_censored_trades": cand_window_end,
            "anchor_censored_entries": anchor.censored_entry_count,
            "candidate_censored_entries": candidate.censored_entry_count,
            "comparison_status": comparison_status,
            "incompatible_reasons": compatibility["mismatch_reasons"],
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
    common_horizon_comparators: Mapping[str, SimulationResult | MultiHorizonReplayResult] | None = None,
    trade_contexts: Mapping[tuple[str, str], TradeDiagnosticContext] | None = None,
    oi_by_symbol: Mapping[str, Sequence[OpenInterest]] | None = None,
    signal_overlap_window_ms: int = DEFAULT_SIGNAL_OVERLAP_WINDOW_MS,
    min_trades_for_conclusion: int = DEFAULT_MIN_TRADES_FOR_CONCLUSION,
    max_censored_fraction: Decimal = DEFAULT_MAX_CENSORED_FRACTION,
    strict_compatibility: bool = False,
    b2_label: str = "FROZEN_B2",
    simple_baseline_label: str = "SIMPLE_DONCHIAN_ATR_BASELINE_V1",
) -> dict:
    """Build deterministic offline B2 attribution report comparing B2 vs Donchian+ATR vs candidates."""
    b2_sim, _ = _unwrap_result(b2_result)
    simple_sim, _ = _unwrap_result(simple_baseline_result)
    candidates = dict(candidates or {})
    common_horizon_comparators = dict(common_horizon_comparators or {})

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

    for name, comparator_item in sorted(common_horizon_comparators.items()):
        if name not in candidates:
            raise ResearchError(
                f"Common-horizon comparator supplied for unknown candidate: {name}"
            )
        comp_sim, _ = _unwrap_result(comparator_item)
        if (comp_sim.config.start_ms, comp_sim.config.end_ms) != (
            b2_sim.config.start_ms,
            b2_sim.config.end_ms,
        ):
            raise ResearchError(
                f"Common-horizon comparator for {name} evaluation window differs from Frozen B2"
            )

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
            strict_compatibility=strict_compatibility,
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
            strict_compatibility=strict_compatibility,
        )
        for name, item in candidates.items()
    }

    common_horizon_attribution = {}
    for name, comparator_item in sorted(common_horizon_comparators.items()):
        comparator_id = (
            comparator_item.strategy_id
            if isinstance(comparator_item, MultiHorizonReplayResult)
            else f"COMMON_HORIZON_COMPARATOR_FOR_{name}"
        )
        common_horizon_attribution[name] = {
            "comparator_id": comparator_id,
            "comparator_summary": summarize_strategy_performance(
                comparator_id,
                comparator_item,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
            ),
            "comparison": compare_against_anchor(
                anchor_id=comparator_id,
                anchor_item=comparator_item,
                candidate_id=name,
                candidate_item=candidates[name],
                signal_overlap_window_ms=signal_overlap_window_ms,
                min_trades_for_conclusion=min_trades_for_conclusion,
                max_censored_fraction=max_censored_fraction,
                strict_compatibility=strict_compatibility,
            ),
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

    fidelities = {_unwrap_meta(item).replay_fidelity for item in all_items.values()}
    qualifications = {_unwrap_meta(item).qualification_status for item in all_items.values()}
    report_fidelity = (
        next(iter(fidelities)) if len(fidelities) == 1 else "MIXED_FIDELITY_INCOMPATIBLE"
    )
    report_qualification = (
        REPLAY_QUALIFICATION_PARTITIONED
        if qualifications == {REPLAY_QUALIFICATION_PARTITIONED}
        else REPLAY_QUALIFICATION_SYNTHETIC
    )

    body = jsonable(
        {
            "schema_version": ATTRIBUTION_REPORT_SCHEMA,
            "evidence_class": "OFFLINE_DIAGNOSTIC_ONLY",
            "replay_fidelity": report_fidelity,
            "replay_fidelity_disclosure": REPLAY_FIDELITY_DISCLOSURE,
            "observed_cost_scientific_qualification": False,
            "governance": {
                "promotion_decision": "NONE_DIAGNOSTIC_ONLY",
                "strategy_promoted": False,
                "fabricated_fills": False,
                "inconclusive_preserved": True,
                "replay_fidelity": report_fidelity,
                "observed_cost_scientific_qualification": False,
                "qualification_status": report_qualification,
                "combination_methodology": COMBINATION_METHODOLOGY_LABEL,
                "fixed_baseline_identity": simple_baseline_label,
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
            "common_horizon_entry_attribution": common_horizon_attribution,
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
        f"- Replay Fidelity: `{report['replay_fidelity']}`",
        f"- Observed-Cost Scientific Qualification: `{report['observed_cost_scientific_qualification']}`",
        f"- Qualification Status: `{report['governance']['qualification_status']}`",
        f"- Combination Methodology: `{report['governance']['combination_methodology']}`",
        f"- Promotion Decision: `{report['governance']['promotion_decision']}`",
        f"- Strategy Promoted: `{report['governance']['strategy_promoted']}`",
        f"- Fabricated Fills: `{report['governance']['fabricated_fills']}`",
        "",
        "## Strategy Full-Calendar Summary",
        "",
        "| Strategy | Trades | Gross E[R] | Net E[R] | Cum Net R | Win Rate | Payoff Ratio | Max DD R | Tail p05 R | Turnover xEq | Pos Active % | Evidence State | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    zero_r = report["zero_r_reference"]
    lines.append(
        f"| `{zero_r['strategy_id']}` | 0 | 0 | 0 | 0 | N/A | N/A | 0 | 0 | 0 | 0 | `{EVIDENCE_VERIFIED_NO_ENTRY}` | `{zero_r['reference_status']}` |"
    )
    for name, row in report["strategies"].items():
        lines.append(
            f"| `{name}` | {row['trade_count']} | {_fmt(row['gross_expectancy_r'])} | "
            f"{_fmt(row['net_expectancy_r'])} | {_fmt(row['cumulative_net_r'])} | "
            f"{_fmt(row['win_rate'])} | {_fmt(row['realized_payoff_ratio'])} | "
            f"{_fmt(row['max_drawdown_r'])} | {_fmt(row['tail_loss_p05_r'])} | "
            f"{_fmt(row['turnover_multiple_of_equity'])} | "
            f"{_fmt(row['position_active_time_fraction'])} | `{row['evidence_state']}` | `{row['diagnostic_status']}` |"
        )

    lines += [
        "",
        f"## Comparisons vs Frozen B2 ({COMBINATION_METHODOLOGY_LABEL})",
        "",
        "| Candidate | Compatible | Horizon Attribution | Overlap Trades | Exclusive Trades | Overlap Contrib R | Exclusive Contrib R | Full-Cal Delta R | 50/50 Cum R | Censored Pairs | Status |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for name, comp in report["comparisons_vs_b2"].items():
        tb = comp["trade_overlap_breakdown"]
        fc = comp["full_calendar_portfolio_contribution"]
        cs = comp["censoring_and_status"]
        ha = comp["horizon_attribution"]
        ov_count = (
            tb["candidate_overlap_same_dir"]["trade_count"]
            + tb["candidate_overlap_opposing_dir"]["trade_count"]
        )
        ex_count = tb["candidate_exclusive_opportunities"]["trade_count"]
        lines.append(
            f"| `{name}` | `{comp['compatibility']['status']}` | `{ha['horizon_confounding_status']}` | "
            f"{ov_count} | {ex_count} | "
            f"{_fmt(fc['candidate_overlap_contribution_r'])} | "
            f"{_fmt(fc['candidate_exclusive_contribution_r'])} | "
            f"{_fmt(fc['full_calendar_delta_cumulative_net_r'])} | "
            f"{_fmt(fc['combined_50_50_cumulative_net_r'])} | "
            f"{cs['censored_pair_count']} | `{cs['comparison_status']}` |"
        )

    if report.get("common_horizon_entry_attribution"):
        lines += [
            "",
            "## Common-Horizon Entry-Mechanism Attribution",
            "",
            "| Candidate | Comparator | Horizon Attribution | Full-Cal Delta R | Status |",
            "| --- | --- | --- | ---: | --- |",
        ]
        for name, item in report["common_horizon_entry_attribution"].items():
            comp = item["comparison"]
            lines.append(
                f"| `{name}` | `{item['comparator_id']}` | "
                f"`{comp['horizon_attribution']['horizon_confounding_status']}` | "
                f"{_fmt(comp['full_calendar_portfolio_contribution']['full_calendar_delta_cumulative_net_r'])} | "
                f"`{comp['censoring_and_status']['comparison_status']}` |"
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
