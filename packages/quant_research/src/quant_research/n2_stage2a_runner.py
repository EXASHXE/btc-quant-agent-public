"""Track N2 (120h Funding Carry + Flow Exhaustion) Stage 2A Empirical Study Runner.

Implements the owner-authorized single-arm Stage 2A empirical evaluation for
``MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1`` at the **120h primary holding cap ONLY**
(``+1`` trial, ``M_global: 24 -> 25``, cumulative ``DSR_INCREMENT = +6`` from ``19``,
``DEV_ONLY`` SQLite, ``HOLDOUT = LOCKED``, ``holdout_reads = 0``, ``oi_rows_read = 0``).

Hard governance & anti-leakage invariants (fail-closed via ``ResearchError``):
- Single-arm horizon lock: strictly ``max_hold_hours == 120``; ``168h`` or any other
  horizon raises ``ResearchError`` and is never evaluated, computed, or inspected.
- Read-only SQLite isolation: opens ``dev_research.sqlite`` via
  ``mode=ro&immutable=1`` with ``PRAGMA trusted_schema=OFF`` and
  ``PRAGMA query_only=ON``, rejecting any holdout path, ``SEALED_APP_ID`` header,
  ``SEALED_FINAL_HOLDOUT`` metadata role, or row with ``available_ms > 2026-05-01T00:00:00Z``.
- Strategy immutability: reuses untouched ``N2FundingCarryStrategy`` and
  ``N2FundingCarrySimulator`` from ``n2_funding_carry.py`` with zero parameter or
  threshold tuning and zero OI reads (``oi=()``).
- Partition separation & boundary hygiene: Package-2 ``DEV`` and ``WF1``-``WF6``
  evaluated strictly separately (never pooled), with ``121h`` symmetric purge/embargo
  and ``STRICT_COMPLETE_IN_WINDOW`` entry censoring (zero ``WINDOW_END`` exits).
- Exact signed archived funding cashflow + Base all-taker friction (`5 bps` fee +
  `1.5 bps` slip/side = `13 bps` RT) + exact 3-way PnL attribution (`ALPHA-02`).
- ``BAR_MODELED_REPLAY`` fidelity disclosure: never claims observed L2 execution.
- Exact ``Decimal`` arithmetic under ``@exact``; zero binary float literals.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ._common import (
    DAY,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    exact,
    timestamp,
)
from .baseline_b2 import InstrumentModel
from .costs import BPS, CostModel
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, SEALED_FINAL_HOLDOUT, MarketTape, _decode
from .exp0_admission import canonical_value, domain_digest
from .interfaces import Decision
from .metrics import deflated_sharpe_ratio, mean, percentile, ratio, sharpe_profile
from .multi_horizon_replay import (
    REPLAY_FIDELITY_BAR_MODELED,
    REPLAY_FIDELITY_DISCLOSURE,
    TIER_3_ALL_TAKER_LABEL,
)
from .n2_funding_carry import (
    ALL_PARTITION_NAMES,
    CARRY_NORMALIZATION_EXIT_REASON,
    DEFAULT_DEV_SQLITE_PATH,
    DEFAULT_N2_SPEC,
    DEFAULT_UNIVERSE,
    DEV_PARTITION_NAME,
    HOLDOUT_START_ISO,
    HOLDOUT_START_MS,
    MATCHED_CONTROL_FAMILY,
    N2_BASE_COSTS,
    N2_CANONICAL_INSTRUMENTS,
    N2_HORIZON_BUCKET,
    N2_MECHANISM_CLASS,
    N2_PRIMARY_HORIZON_HOURS,
    N2_PURGE_EMBARGO_HOURS,
    N2_STRATEGY_ID,
    N2_TIER3_COSTS,
    N2_WARMUP_BARS,
    WARMUP_START_MS,
    WF_PARTITION_NAMES,
    WIDTH_5M,
    EarlyExitEvent,
    MatchedControlPair,
    N2FundingCarrySimulator,
    N2FundingCarrySpec,
    N2FundingCarryStrategy,
    N2SimulationResult,
    PreCutOpportunityRecord,
    _count_120h_clusters,
    _debounce_per_symbol_120h,
    apply_carry_haircut_stress,
    build_matched_non_crowded_controls,
    compare_treatment_vs_control,
    compute_aggregate_attribution,
    compute_carry_only_diagnostic,
    compute_trade_attribution,
    n2_canonical_partition_windows,
)
from .protocol_v2_diagnostics import (
    ClusterBootstrapResult,
    ClusterObservation,
    WinnerConcentrationReport,
    assign_time_clusters,
    cluster_bootstrap_expectancy,
    evaluate_winner_concentration_sensitivity,
)
from .records import Kline
from .simulator import (
    CONSERVATIVE_STOP_FIRST,
    FIXED_INITIAL_RISK,
    NEXT_BAR_OPEN,
    PreparedSignals,
    SimulationConfig,
    Trade,
)
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Locked Study Constants, Trial Accounting & Decision Policy Thresholds
# ---------------------------------------------------------------------------

N2_STAGE2A_SCHEMA_VERSION = "QUANT_RESEARCH_N2_STAGE2A_EMPIRICAL_V1"
N2_STAGE2A_TASK_ID = "PKG-V15-N2-STAGE2A-EMPIRICAL-20261207"
N2_STAGE2A_REPORT_DOMAIN = "QUANT/V15/N2/STAGE2A/EMPIRICAL_REPORT/V1"

M_GLOBAL_BASELINE = 19
M_GLOBAL_BEFORE = 24
TRIAL_INCREMENT = 1
M_GLOBAL_AFTER = M_GLOBAL_BEFORE + TRIAL_INCREMENT  # 25
CUMULATIVE_DSR_INCREMENT = M_GLOBAL_AFTER - M_GLOBAL_BASELINE  # +6 from 19

DEFAULT_INITIAL_EQUITY_USDT = D("10000")
DEFAULT_TARGET_RISK_USDT = D("100")
DEFAULT_INITIAL_EQUITY_R = D("100")
DEFAULT_BOOTSTRAP_RESAMPLES = 2000
DEFAULT_BOOTSTRAP_SEED = 20261207

# Canonical exit reason labels required for Track N2 Stage 2A reporting
EXIT_LABEL_HARD_STOP = "HARD_STOP"
EXIT_LABEL_FUNDING_NORM = "FUNDING_NORM_EARLY_EXIT"
EXIT_LABEL_TIME_120H = "TIME_EXIT_120H"
EXIT_LABEL_WINDOW_END = "WINDOW_END"

# Pragmatic Exploratory Decision Policy Thresholds (evaluated strictly on WF1-WF6 ONLY)
L2_PASS_MIN_BASE_MEAN_R = D("0.05")
L2_PASS_MIN_POSITIVE_SYMBOLS = 2
L2_PASS_MAX_MARKED_DD_R = D("15")
L2_PASS_MIN_CARRY_HAIRCUT_MEAN_R = ZERO

EXPLORATORY_MIN_BASE_MEAN_R = D("0.01")
EXPLORATORY_CAVEAT_MIN_BASE_MEAN_R = D("0.02")
EXPLORATORY_MAX_MARKED_DD_R = D("18")

N2_VERDICT_L2_PASS = "L2_PASS (SHADOW_ONLY ceiling)"
N2_VERDICT_EXPLORATORY_PROMISING = "EXPLORATORY_PROMISING"
N2_VERDICT_L2_FAIL = "L2_FAIL / NO_STRATEGY_CHANGE"


# ---------------------------------------------------------------------------
# Fail-Closed Horizon Lock & Read-Only DEV_ONLY SQLite Loader
# ---------------------------------------------------------------------------


def assert_primary_120h_arm_only(horizon_hours: int) -> None:
    """Fail closed if any horizon other than the single authorized 120h arm is requested."""
    if type(horizon_hours) is not int or horizon_hours != N2_PRIMARY_HORIZON_HOURS:
        raise ResearchError(
            f"STAGE2A_SINGLE_ARM_LOCK: only horizon_hours={N2_PRIMARY_HORIZON_HOURS} is "
            f"authorized for {N2_STAGE2A_TASK_ID}; got {horizon_hours!r} (168h is strictly forbidden)"
        )


def assert_n2_dev_only_sqlite_path(db_path: str | Path) -> Path:
    """Fail closed if a SQLite path references or contains Final Holdout data."""
    resolved = Path(db_path).expanduser().resolve()
    if "holdout" in resolved.name.casefold():
        raise ResearchError(
            f"HOLDOUT_LOCKED: forbidden holdout filename rejected fail-closed: {resolved}"
        )
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"DEV_ONLY SQLite file not found: {resolved}")
    with resolved.open("rb") as fh:
        header = fh.read(72)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ResearchError(f"File is not a SQLite 3 database: {resolved}")
    app_id = int.from_bytes(header[68:72], "big")
    if app_id == SEALED_APP_ID:
        raise ResearchError(
            f"HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT application_id rejected fail-closed: {resolved}"
        )
    if app_id != APP_ID:
        raise ResearchError(
            f"Unexpected SQLite application_id={hex(app_id)} (expected {hex(APP_ID)}): {resolved}"
        )
    return resolved


@dataclass(frozen=True, slots=True)
class LoadedN2DevDataset:
    """Read-only DEV_ONLY tapes and provenance metadata with explicit guard counters."""

    db_path: str
    store_role: str
    store_end_ms: int
    holdout_reads: int
    oi_rows_read: int
    max_observed_available_ms: int
    row_counts_by_symbol: Mapping[str, Mapping[str, int]]
    tapes: Mapping[str, MarketTape]


def load_n2_dev_only_tapes(
    db_path: str | Path = DEFAULT_DEV_SQLITE_PATH,
    *,
    symbols: Sequence[str] = DEFAULT_UNIVERSE,
    warmup_start_ms: int = WARMUP_START_MS,
    end_ms: int = HOLDOUT_START_MS,
) -> LoadedN2DevDataset:
    """Load strictly pre-holdout 5m/4h/1d klines + funding from DEV_ONLY SQLite.

    Opens strictly with ``mode=ro&immutable=1``, ``PRAGMA trusted_schema=OFF``,
    and ``PRAGMA query_only=ON``. Never reads OI (``oi=()``) and rejects any
    holdout store or post-cutoff row fail-closed.
    """
    resolved = assert_n2_dev_only_sqlite_path(db_path)
    timestamp(warmup_start_ms)
    timestamp(end_ms)
    if end_ms > HOLDOUT_START_MS or warmup_start_ms >= end_ms:
        raise ResearchError(
            f"HOLDOUT_LOCKED: requested range [{warmup_start_ms}, {end_ms}) violates "
            f"DEV_ONLY cutoff <= {HOLDOUT_START_ISO}"
        )
    ordered_symbols = tuple(sorted(set(symbols)))
    if not ordered_symbols:
        raise ResearchError("At least one symbol is required")

    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        found_app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if found_app_id == SEALED_APP_ID:
            raise ResearchError("HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT rejected fail-closed")
        if found_app_id != APP_ID:
            raise ResearchError(f"Unsupported SQLite application_id={hex(found_app_id)}")

        meta_rows = conn.execute("SELECT key, value FROM store_metadata").fetchall()
        metadata = {str(row["key"]): str(row["value"]) for row in meta_rows}
        role = metadata.get("role", DEV_ONLY)
        if role == SEALED_FINAL_HOLDOUT or role != DEV_ONLY:
            raise ResearchError(
                f"HOLDOUT_LOCKED: SQLite store role must be {DEV_ONLY!r}, got {role!r}"
            )
        store_end_ms = int(metadata["end_ms"]) if "end_ms" in metadata else end_ms
        if store_end_ms > HOLDOUT_START_MS:
            raise ResearchError(
                f"HOLDOUT_LOCKED: SQLite store end_ms={store_end_ms} exceeds {HOLDOUT_START_MS}"
            )

        holdout_kline_count = conn.execute(
            "SELECT COUNT(*) FROM klines WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        holdout_funding_count = conn.execute(
            "SELECT COUNT(*) FROM funding WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        if holdout_kline_count > 0 or holdout_funding_count > 0:
            raise ResearchError(
                f"HOLDOUT_LOCKED: store contains post-cutoff rows "
                f"(klines={holdout_kline_count}, funding={holdout_funding_count})"
            )

        max_seen_ms = 0
        tapes: dict[str, MarketTape] = {}
        row_counts: dict[str, Mapping[str, int]] = {}
        frames_needed = ("5m", "4h", "1d")

        for symbol in ordered_symbols:
            bars_by_frame: dict[str, tuple[Kline, ...]] = {}
            counts: dict[str, int] = {}
            for frame in frames_needed:
                rows = conn.execute(
                    "SELECT * FROM klines WHERE symbol=? AND frame=? "
                    "AND available_ms>=? AND available_ms<? ORDER BY available_ms",
                    (symbol, frame, warmup_start_ms, end_ms),
                ).fetchall()
                decoded = tuple(_decode("klines", r) for r in rows)
                if decoded and decoded[-1].available_ms >= HOLDOUT_START_MS:
                    raise ResearchError("HOLDOUT_LOCKED: post-cutoff kline encountered")
                if decoded:
                    max_seen_ms = max(max_seen_ms, decoded[-1].available_ms)
                bars_by_frame[frame] = decoded
                counts[frame] = len(decoded)

            f_rows = conn.execute(
                "SELECT * FROM funding WHERE symbol=? AND available_ms>=? AND available_ms<? "
                "ORDER BY available_ms",
                (symbol, warmup_start_ms, end_ms),
            ).fetchall()
            decoded_funding = tuple(_decode("funding", r) for r in f_rows)
            if decoded_funding and decoded_funding[-1].available_ms >= HOLDOUT_START_MS:
                raise ResearchError("HOLDOUT_LOCKED: post-cutoff funding row encountered")
            if decoded_funding:
                max_seen_ms = max(max_seen_ms, decoded_funding[-1].available_ms)
            counts["funding"] = len(decoded_funding)
            counts["oi"] = 0

            tapes[symbol] = MarketTape(
                symbol=symbol,
                bars=MappingProxyType(bars_by_frame),
                funding=decoded_funding,
                oi=(),
            )
            row_counts[symbol] = MappingProxyType(counts)
    finally:
        conn.close()

    return LoadedN2DevDataset(
        db_path=str(resolved),
        store_role=role,
        store_end_ms=store_end_ms,
        holdout_reads=0,
        oi_rows_read=0,
        max_observed_available_ms=max_seen_ms,
        row_counts_by_symbol=MappingProxyType(row_counts),
        tapes=MappingProxyType(tapes),
    )


# ---------------------------------------------------------------------------
# Exact Distribution, Holding Duration, Attribution, MTM & Bootstrap Helpers
# ---------------------------------------------------------------------------


def _canonical_exit_label(raw_reason: str) -> str:
    if raw_reason == "HARD_STOP":
        return EXIT_LABEL_HARD_STOP
    if raw_reason == CARRY_NORMALIZATION_EXIT_REASON:
        return EXIT_LABEL_FUNDING_NORM
    if raw_reason == "TIME_EXIT":
        return EXIT_LABEL_TIME_120H
    if raw_reason == "WINDOW_END":
        return EXIT_LABEL_WINDOW_END
    return raw_reason


@exact
def compute_cvar_05(values: Sequence[Decimal]) -> Decimal | None:
    """Mean of the worst 5% of observations with fractional boundary weighting."""
    sample = sorted(decimal(v) for v in values)
    n = len(sample)
    if n == 0:
        return None
    tail = D("0.05") * D(n)
    whole = int(tail)
    frac = tail - whole
    if whole == 0:
        return sample[0]
    total = sum(sample[:whole], ZERO)
    if frac > 0 and whole < n:
        total += sample[whole] * frac
    return total / tail


@exact
def summarize_r_distribution(values: Sequence[Decimal]) -> dict[str, Any]:
    """Compute exact distribution statistics over trade-level R values."""
    sample = tuple(decimal(v) for v in values)
    n = len(sample)
    if n == 0:
        return {
            "trade_count": 0,
            "mean_net_r": None,
            "sum_net_r": ZERO,
            "win_count": 0,
            "loss_count": 0,
            "flat_count": 0,
            "win_rate": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "payoff_ratio": None,
            "profit_factor": None,
            "profit_factor_unbounded": False,
            "median_r": None,
            "p10_r": None,
            "p25_r": None,
            "p75_r": None,
            "p90_r": None,
            "cvar_05_r": None,
            "worst_trade_r": None,
            "best_trade_r": None,
        }
    ordered = sorted(sample)
    total_r = sum(sample, ZERO)
    wins = [v for v in sample if v > ZERO]
    losses = [v for v in sample if v < ZERO]
    flats = n - len(wins) - len(losses)
    gross_wins = sum(wins, ZERO)
    gross_losses = -sum(losses, ZERO)
    avg_win = mean(wins)
    avg_loss = mean(losses)
    payoff = (
        ratio(avg_win, -avg_loss)
        if (avg_win is not None and avg_loss is not None and avg_loss < ZERO)
        else None
    )
    return {
        "trade_count": n,
        "mean_net_r": total_r / D(n),
        "sum_net_r": total_r,
        "win_count": len(wins),
        "loss_count": len(losses),
        "flat_count": flats,
        "win_rate": D(len(wins)) / D(n),
        "avg_win_r": avg_win,
        "avg_loss_r": avg_loss,
        "payoff_ratio": payoff,
        "profit_factor": ratio(gross_wins, gross_losses),
        "profit_factor_unbounded": bool(gross_wins > ZERO and gross_losses == ZERO),
        "median_r": percentile(ordered, D("0.50")),
        "p10_r": percentile(ordered, D("0.10")),
        "p25_r": percentile(ordered, D("0.25")),
        "p75_r": percentile(ordered, D("0.75")),
        "p90_r": percentile(ordered, D("0.90")),
        "cvar_05_r": compute_cvar_05(sample),
        "worst_trade_r": ordered[0],
        "best_trade_r": ordered[-1],
    }


@exact
def summarize_trades_with_attribution(trades: Sequence[Trade]) -> dict[str, Any]:
    """Summarize R distribution alongside exact 3-way attribution & R per holding day."""
    dist = summarize_r_distribution([t.net_r for t in trades])
    agg = compute_aggregate_attribution(trades)
    n = len(trades)
    if n == 0:
        return {
            **dist,
            "mean_price_r": None,
            "mean_carry_r": None,
            "mean_friction_r": None,
            "total_price_r": ZERO,
            "total_carry_r": ZERO,
            "total_friction_r": ZERO,
            "mean_holding_hours": None,
            "total_holding_days": ZERO,
            "r_per_holding_day_weighted": None,
        }
    hold_hours = [D(t.closed_ms - t.opened.time_ms) / D(HOUR) for t in trades]
    total_hold_days = sum((D(t.closed_ms - t.opened.time_ms) / D(DAY) for t in trades), ZERO)
    return {
        **dist,
        "mean_price_r": agg.mean_price_r,
        "mean_carry_r": agg.mean_carry_r,
        "mean_friction_r": agg.mean_friction_r,
        "total_price_r": agg.total_price_r,
        "total_carry_r": agg.total_carry_r,
        "total_friction_r": agg.total_friction_r,
        "mean_holding_hours": sum(hold_hours, ZERO) / D(n),
        "total_holding_days": total_hold_days,
        "r_per_holding_day_weighted": (
            agg.total_net_r / total_hold_days if total_hold_days > ZERO else None
        ),
    }


@exact
def compute_holding_duration_and_r_per_day(trades: Sequence[Trade]) -> dict[str, Any]:
    """Compute holding-duration distribution (hours/days) and R per holding day."""
    n = len(trades)
    if n == 0:
        return {
            "trade_count": 0,
            "min_hours": None,
            "p25_hours": None,
            "median_hours": None,
            "mean_hours": None,
            "p75_hours": None,
            "p90_hours": None,
            "max_hours": None,
            "total_holding_days": ZERO,
            "mean_holding_days": None,
            "r_per_holding_day_weighted": None,
            "mean_trade_r_per_holding_day": None,
            "carry_r_per_holding_day_weighted": None,
            "price_r_per_holding_day_weighted": None,
            "duration_buckets": {
                "lt_24h": 0,
                "24h_to_48h": 0,
                "48h_to_72h": 0,
                "72h_to_lt_120h": 0,
                "eq_120h": 0,
            },
        }

    hours_list: list[Decimal] = []
    days_list: list[Decimal] = []
    trade_r_per_day: list[Decimal] = []
    buckets = {
        "lt_24h": 0,
        "24h_to_48h": 0,
        "48h_to_72h": 0,
        "72h_to_lt_120h": 0,
        "eq_120h": 0,
    }
    agg = compute_aggregate_attribution(trades)

    for tr in trades:
        dur_ms = tr.closed_ms - tr.opened.time_ms
        if dur_ms < 0:
            raise ResearchError("Negative trade holding duration")
        h_val = D(dur_ms) / D(HOUR)
        d_val = D(dur_ms) / D(DAY)
        hours_list.append(h_val)
        days_list.append(d_val)
        if d_val > ZERO:
            trade_r_per_day.append(tr.net_r / d_val)
        if h_val < D(24):
            buckets["lt_24h"] += 1
        elif h_val < D(48):
            buckets["24h_to_48h"] += 1
        elif h_val < D(72):
            buckets["48h_to_72h"] += 1
        elif h_val < D(120):
            buckets["72h_to_lt_120h"] += 1
        else:
            buckets["eq_120h"] += 1

    ordered_h = sorted(hours_list)
    total_days = sum(days_list, ZERO)
    return {
        "trade_count": n,
        "min_hours": ordered_h[0],
        "p25_hours": percentile(ordered_h, D("0.25")),
        "median_hours": percentile(ordered_h, D("0.50")),
        "mean_hours": sum(hours_list, ZERO) / D(n),
        "p75_hours": percentile(ordered_h, D("0.75")),
        "p90_hours": percentile(ordered_h, D("0.90")),
        "max_hours": ordered_h[-1],
        "total_holding_days": total_days,
        "mean_holding_days": total_days / D(n),
        "r_per_holding_day_weighted": (
            agg.total_net_r / total_days if total_days > ZERO else None
        ),
        "mean_trade_r_per_holding_day": (
            sum(trade_r_per_day, ZERO) / D(len(trade_r_per_day)) if trade_r_per_day else None
        ),
        "carry_r_per_holding_day_weighted": (
            agg.total_carry_r / total_days if total_days > ZERO else None
        ),
        "price_r_per_holding_day_weighted": (
            agg.total_price_r / total_days if total_days > ZERO else None
        ),
        "duration_buckets": buckets,
    }


@exact
def compute_n2_exit_reason_breakdown(
    trades: Sequence[Trade],
    early_exit_events: Sequence[EarlyExitEvent],
) -> dict[str, Any]:
    """Break down N2 exits into HARD_STOP, FUNDING_NORM_EARLY_EXIT, TIME_EXIT_120H + ALPHA-02 audit."""
    canonical_counts = {
        EXIT_LABEL_HARD_STOP: 0,
        EXIT_LABEL_FUNDING_NORM: 0,
        EXIT_LABEL_TIME_120H: 0,
        EXIT_LABEL_WINDOW_END: 0,
    }
    raw_counts: dict[str, int] = defaultdict(int)
    grouped_trades: dict[str, list[Trade]] = defaultdict(list)

    for tr in trades:
        raw = tr.exits[-1].reason
        raw_counts[raw] += 1
        canon = _canonical_exit_label(raw)
        canonical_counts[canon] = canonical_counts.get(canon, 0) + 1
        grouped_trades[canon].append(tr)

    by_reason_summary = {
        label: summarize_trades_with_attribution(grouped_trades.get(label, ()))
        for label in (EXIT_LABEL_HARD_STOP, EXIT_LABEL_FUNDING_NORM, EXIT_LABEL_TIME_120H)
    }

    executed_early = sum(
        1 for ev in early_exit_events if ev.outcome == CARRY_NORMALIZATION_EXIT_REASON
    )
    preempted_early = sum(
        1 for ev in early_exit_events if ev.outcome == "PREEMPTED_BY_HARD_STOP"
    )
    strictly_after_4h = all(ev.fill_time_ms > ev.signal_close_ms for ev in early_exit_events)
    if not strictly_after_4h:
        raise ResearchError("ALPHA-02 violation: early exit fill_time_ms <= signal_close_ms")

    return {
        "total_trades": len(trades),
        "canonical_counts": canonical_counts,
        "raw_terminal_reason_counts": dict(sorted(raw_counts.items())),
        "window_end_count": canonical_counts[EXIT_LABEL_WINDOW_END],
        "by_reason_summary": by_reason_summary,
        "alpha02_early_exit_audit": {
            "triggered_events": len(early_exit_events),
            "executed_funding_norm_exits": executed_early,
            "preempted_by_hard_stop": preempted_early,
            "all_strictly_after_4h_close": strictly_after_4h,
        },
    }


@exact
def compute_n2_mtm_and_realized_portfolio_risk(
    trades: Sequence[Trade],
    *,
    tapes: Mapping[str, MarketTape],
    windows: Sequence[Window],
    initial_equity_r: Decimal = DEFAULT_INITIAL_EQUITY_R,
    trial_count_m_global: int = M_GLOBAL_AFTER,
) -> dict[str, Any]:
    """Compute MARK_TO_MARKET_5M_CLOSE daily R equity, marked DD, realized DD & DSR.

    Uses **exact signed archived funding cashflow** (both favorable receipts and
    adverse debits), matching Track N2's directional-carry economics. Admitted UTC
    dates are strictly the union of calendar days covered by ``windows``.
    """
    ordered = tuple(
        sorted(trades, key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms))
    )
    admitted_days = sorted(
        {
            day
            for win in windows
            for day in range(win.start_ms // DAY, (win.end_ms - 1) // DAY + 1)
        }
    )

    cash_r_by_time: dict[int, Decimal] = defaultdict(lambda: ZERO)
    daily_cash_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        risk = trade.initial_risk
        sign = trade.intent.entry.sign
        entry_flow = -trade.opened.fee / risk
        cash_r_by_time[trade.opened.time_ms] += entry_flow
        daily_cash_r[trade.opened.time_ms // DAY] += entry_flow
        for f_row in trade.funding:
            # Exact signed archived funding cashflow (directional carry basis)
            flow = f_row.cashflow / risk
            cash_r_by_time[f_row.time_ms] += flow
            daily_cash_r[f_row.time_ms // DAY] += flow
        for x_row in trade.exits:
            flow = (sign * (x_row.price - trade.opened.price) * x_row.quantity - x_row.fee) / risk
            cash_r_by_time[x_row.time_ms] += flow
            daily_cash_r[x_row.time_ms // DAY] += flow

    # Realized cash-flow drawdown in R space (exact event timestamps)
    eq_r = peak_r = realized_max_dd_r = ZERO
    for _, flow in sorted(cash_r_by_time.items()):
        eq_r += flow
        peak_r = max(peak_r, eq_r)
        realized_max_dd_r = max(realized_max_dd_r, peak_r - eq_r)

    # Mark-to-market unrealized R at each UTC midnight cut (last 5m close before cut)
    bars_by_symbol = {sym: tape.bars.get("5m", ()) for sym, tape in tapes.items()}
    marks: dict[tuple[str, int], Decimal] = {}
    unrealized_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        sym = trade.intent.entry.symbol
        sign = trade.intent.entry.sign
        remaining = trade.opened.quantity
        exit_index = 0
        for day in range(trade.opened.time_ms // DAY, trade.closed_ms // DAY):
            cut = (day + 1) * DAY
            while exit_index < len(trade.exits) and trade.exits[exit_index].time_ms < cut:
                remaining -= trade.exits[exit_index].quantity
                exit_index += 1
            if remaining <= ZERO:
                break
            key = (sym, day)
            if key not in marks:
                bars = bars_by_symbol.get(sym, ())
                idx = bisect_left(bars, cut, key=lambda bar: bar.available_ms) - 1
                if idx < 0 or bars[idx].close_ms != cut - WIDTH_5M:
                    raise ResearchError(f"Missing 5m mark for {sym} before UTC cut {cut}")
                marks[key] = bars[idx].close
            unrealized_r[day] += (
                sign * remaining * (marks[key] - trade.opened.price) / trade.initial_risk
            )

    balance_r = previous_r = peak_mtm_r = initial_equity_r
    marked_max_dd_r = ZERO
    marked_max_dd_pct = ZERO
    returns_r: list[Decimal] = []
    daily_r_changes: list[Decimal] = []
    valid_returns = True

    for day in admitted_days:
        balance_r += daily_cash_r[day]
        marked_eq_r = balance_r + unrealized_r[day]
        peak_mtm_r = max(peak_mtm_r, marked_eq_r)
        dd_r = peak_mtm_r - marked_eq_r
        marked_max_dd_r = max(marked_max_dd_r, dd_r)
        if peak_mtm_r > ZERO:
            marked_max_dd_pct = max(marked_max_dd_pct, dd_r * D(100) / peak_mtm_r)
        daily_r_changes.append(marked_eq_r - previous_r)
        if previous_r > ZERO:
            returns_r.append((marked_eq_r - previous_r) / previous_r)
        else:
            valid_returns = False
        previous_r = marked_eq_r

    expected_sum_r = sum((tr.net_r for tr in ordered), ZERO)
    equity_delta_r = previous_r - initial_equity_r
    if abs(equity_delta_r - expected_sum_r) > D("1e-20"):
        raise ResearchError(
            f"MTM equity reconciliation mismatch: delta={equity_delta_r} vs sum_net_r={expected_sum_r}"
        )

    profile = (
        sharpe_profile(returns_r, day_indices=admitted_days)
        if (valid_returns and admitted_days)
        else None
    )
    annualized_sharpe = (
        profile["sharpe"] * D(365).sqrt()
        if (profile is not None and profile["sharpe"] is not None)
        else None
    )
    dsr_global = (
        deflated_sharpe_ratio(profile, (), trial_count_m_global)
        if profile is not None
        else None
    )
    psr_zero_benchmark = (
        deflated_sharpe_ratio(profile, (), 1)["value"]
        if profile is not None
        else None
    )

    return {
        "basis": "MARK_TO_MARKET_5M_CLOSE",
        "funding_basis": "EXACT_SIGNED_ARCHIVED_FUNDING_CASHFLOW",
        "initial_equity_r": initial_equity_r,
        "admitted_utc_days": len(admitted_days),
        "ending_marked_equity_r": previous_r,
        "equity_reconciliation_ok": True,
        "marked_max_drawdown_r": marked_max_dd_r,
        "marked_max_drawdown_percent": marked_max_dd_pct,
        "realized_max_drawdown_r": realized_max_dd_r,
        "daily_sharpe_profile": profile,
        "annualized_mtm_sharpe": annualized_sharpe,
        "psr_vs_zero_benchmark": psr_zero_benchmark,
        "dsr_m_global": {
            "trial_count": trial_count_m_global,
            "value": None if dsr_global is None else dsr_global["value"],
            "benchmark_daily_sharpe": (
                None if dsr_global is None else dsr_global["benchmark_daily_sharpe"]
            ),
            "observed_trial_sharpes": (
                0 if dsr_global is None else dsr_global["observed_trial_sharpes"]
            ),
            "status": (
                "AVAILABLE"
                if (dsr_global is not None and dsr_global["value"] is not None)
                else "UNAVAILABLE_INSUFFICIENT_COMPATIBLE_MARKED_SHARPE_SUMMARIES"
            ),
            "n_eff_days": None if profile is None else profile["n_eff_days"],
        },
        "nonzero_mtm_days": sum(1 for chg in daily_r_changes if chg != ZERO),
    }


@exact
def compute_dependence_bootstrap(
    observations: Sequence[ClusterObservation],
    *,
    gap_hours: int = N2_PRIMARY_HORIZON_HOURS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Synchronized cross-symbol cluster-bootstrap with +1 finite-sample p-value correction."""
    clustered = assign_time_clusters(
        observations,
        cluster_window_ms=gap_hours * HOUR,
        mode="CONNECTED_GAP",
    )
    res: ClusterBootstrapResult = cluster_bootstrap_expectancy(
        clustered,
        resamples=resamples,
        seed=seed,
        confidence_levels=(D("0.60"), D("0.80"), D("0.95")),
    )
    n = res.observation_count
    rs = [obs.net_r for obs in clustered]
    se_iid: Decimal | None = None
    n_eff_deff: Decimal | None = None
    if n >= 2:
        avg = sum(rs, ZERO) / D(n)
        var_iid = sum(((v - avg) ** 2 for v in rs), ZERO) / D(n - 1)
        se_iid = (var_iid / D(n)).sqrt()
        if res.bootstrap_se_r is not None and res.bootstrap_se_r > ZERO and var_iid > ZERO:
            raw_neff = var_iid / (res.bootstrap_se_r ** 2)
            n_eff_deff = min(D(n), raw_neff)

    return {
        "gap_hours": gap_hours,
        "observation_count": n,
        "cluster_count_K": res.cluster_count,
        "n_eff_kish": res.effective_cluster_count,
        "n_eff_deff": n_eff_deff,
        "min_cluster_size": res.min_cluster_size,
        "max_cluster_size": res.max_cluster_size,
        "point_expectancy_r": res.point_expectancy_r,
        "bootstrap_mean_r": res.bootstrap_mean_r,
        "bootstrap_se_r": res.bootstrap_se_r,
        "iid_se_r": se_iid,
        "lower_80_ci": res.intervals["0.80"]["lower"],
        "upper_80_ci": res.intervals["0.80"]["upper"],
        "lower_80_one_sided": res.intervals["0.60"]["lower"],
        "ci_95_lower": res.intervals["0.95"]["lower"],
        "ci_95_upper": res.intervals["0.95"]["upper"],
        "one_sided_p_value_plus_one": res.one_sided_p_value,
        "resamples": res.resamples,
        "seed": res.seed,
        "sparse_cluster_warning": res.sparse_cluster_warning,
        "insufficient_clusters": res.insufficient_clusters,
        "uncertainty_disclosure": res.uncertainty_disclosure,
    }


@exact
def compute_top3_concentration(
    trade_records: Sequence[tuple[str, str, int, Decimal]],
) -> dict[str, Any]:
    """Compute Protocol V2 L1WO/L2WO + explicit Top-3 winner concentration sensitivity."""
    net_rs = tuple(row[3] for row in trade_records)
    sol_a3: WinnerConcentrationReport = evaluate_winner_concentration_sensitivity(net_rs)
    positives = sorted(
        (row for row in trade_records if row[3] > ZERO), key=lambda r: (-r[3], r[2], r[0])
    )
    top3 = positives[:3]
    n = len(trade_records)
    total_r = sum(net_rs, ZERO)
    gross_pos = sum((row[3] for row in positives), ZERO)
    top3_sum = sum((row[3] for row in top3), ZERO)
    drop3 = len(top3)
    l3wo_n = n - drop3
    l3wo_sum = total_r - top3_sum if l3wo_n > 0 else None
    l3wo_mean = (l3wo_sum / D(l3wo_n)) if (l3wo_sum is not None and l3wo_n > 0) else None
    return {
        "sol_a3_report": sol_a3.to_canonical_dict(),
        "top3_trades": [
            {
                "signal_id": sig_id,
                "symbol": sym,
                "decision_ms": dec_ms,
                "net_r": val,
            }
            for sig_id, sym, dec_ms, val in top3
        ],
        "top3_sum_r": top3_sum,
        "top3_share_of_net_r": (top3_sum / total_r) if total_r > ZERO else None,
        "top3_share_of_gross_wins": (top3_sum / gross_pos) if gross_pos > ZERO else None,
        "l3wo_trade_count": l3wo_n,
        "l3wo_sum_r": l3wo_sum,
        "l3wo_expectancy_r": l3wo_mean,
    }


# ---------------------------------------------------------------------------
# Per-Partition Causal Scan, Primary Replay & Matched Non-Crowded Control
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _N2PartitionSymbolScan:
    partition: str
    symbol: str
    window: Window
    prepared: PreparedSignals
    funnel_stats: Mapping[str, int]
    regime_bar_counts: Mapping[str, int]
    precut_raw_records: tuple[PreCutOpportunityRecord, ...]


def _scan_n2_partition_symbol(
    *,
    partition: str,
    window: Window,
    tape: MarketTape,
    spec: N2FundingCarrySpec,
    instrument: InstrumentModel,
    cost_model: CostModel,
) -> _N2PartitionSymbolScan:
    """Single strictly causal pass over finalized 4H closes in ``window`` using untouched N2."""
    strategy = N2FundingCarryStrategy(
        spec=spec,
        instrument=instrument,
        cost_model=cost_model,
    )
    warmup = dict(N2_WARMUP_BARS)
    decisions: list[Decision] = []
    regime_counts: dict[str, int] = defaultdict(int)
    raw_records: list[PreCutOpportunityRecord] = []
    stats = {
        "total_4h_bars": 0,
        "warmup_or_gap_rejected": 0,
        "missing_taker_flow_rejected": 0,
        "shock_state_f_rejected": 0,
        "non_shock_valid_4h_bars": 0,
        "funding_dislocation_short_bars": 0,
        "funding_dislocation_long_bars": 0,
        "flow_exhaustion_confirmed_bars": 0,
        "raw_executable_4h_bars": 0,
        "right_boundary_censored_4h_bars": 0,
        "precut_eligible_raw_4h_signals": 0,
    }
    entry_delay_ms = WIDTH_5M

    previous: int | None = None
    for bar in tape.execution_bars(window.start_ms, window.end_ms):
        now = bar.close_ms
        gap = previous is not None and bar.open_ms != previous
        previous = now
        if gap:
            strategy.reset(tape.symbol)
            decisions.append(Decision(tape.symbol, now, "DATA_GAP", ("MISSING_5M_EXECUTION_BAR",)))
        if not strategy.accepts_decision_time(now):
            continue

        stats["total_4h_bars"] += 1
        try:
            market = tape.slice(now, warmup_bars=warmup)
        except ResearchError:
            stats["warmup_or_gap_rejected"] += 1
            continue

        diag = strategy.evaluate_with_diagnostics(market)
        decisions.extend(diag.decisions)
        if diag.regime_snapshot is not None:
            regime_counts[diag.regime_snapshot.state.value] += 1

        if any(
            r.startswith(("FEATURE_WARMUP", "DATA_GAP", "MISSING_FUNDING", "STALE_FUNDING"))
            for r in diag.reasons
        ):
            stats["warmup_or_gap_rejected"] += 1
            continue
        if "EXCLUDED_STATE_F_SHOCK_DISLOCATION" in diag.reasons:
            stats["shock_state_f_rejected"] += 1
            continue
        if any(r.startswith("EXCLUDED_REGIME:") for r in diag.reasons):
            stats["warmup_or_gap_rejected"] += 1
            continue
        if "MISSING_TAKER_FLOW_DATA" in diag.reasons:
            stats["missing_taker_flow_rejected"] += 1
            continue

        stats["non_shock_valid_4h_bars"] += 1
        feat = diag.features
        if feat is not None and feat.funding_candidate_direction is not None:
            if feat.funding_candidate_direction == "SHORT":
                stats["funding_dislocation_short_bars"] += 1
            else:
                stats["funding_dislocation_long_bars"] += 1
            if feat.flow_exhaustion_ok:
                stats["flow_exhaustion_confirmed_bars"] += 1

        if diag.code == "EXECUTABLE" and diag.decisions and diag.decisions[0].intent is not None:
            stats["raw_executable_4h_bars"] += 1
            if now + entry_delay_ms + spec.max_hold_ms >= window.end_ms:
                stats["right_boundary_censored_4h_bars"] += 1
                continue
            stats["precut_eligible_raw_4h_signals"] += 1
            intent = diag.decisions[0].intent
            assert feat is not None and diag.direction is not None
            raw_records.append(
                PreCutOpportunityRecord(
                    partition=partition,
                    symbol=tape.symbol,
                    decision_ms=now,
                    direction=diag.direction,
                    regime_state=feat.regime_state,
                    r_24h=feat.r_24h,
                    z_30d=feat.z_30d,
                    delta_tbr=feat.delta_tbr if feat.delta_tbr is not None else ZERO,
                    signal_id=intent.entry.signal_id,
                )
            )

    prepared = PreparedSignals(
        start_ms=window.start_ms,
        end_ms=window.end_ms,
        symbols=(tape.symbol,),
        spec_hash=strategy.spec.spec_hash,
        decisions=tuple(sorted(decisions, key=lambda r: (r.decision_ms, r.symbol))),
        warmup_bars=warmup,
    )
    return _N2PartitionSymbolScan(
        partition=partition,
        symbol=tape.symbol,
        window=window,
        prepared=prepared,
        funnel_stats=MappingProxyType(stats),
        regime_bar_counts=MappingProxyType(dict(sorted(regime_counts.items()))),
        precut_raw_records=tuple(raw_records),
    )


def _simulate_matched_controls_for_partition(
    *,
    partition: str,
    window: Window,
    treatment_trades: Sequence[Trade],
    tapes: Mapping[str, MarketTape],
    spec: N2FundingCarrySpec,
    instruments: Mapping[str, InstrumentModel],
    base_config: SimulationConfig,
) -> dict[str, Any]:
    """Build and simulate 1-to-1 causal matched non-crowded controls for one partition."""
    treatment_intents = tuple(tr.intent for tr in treatment_trades)
    if not treatment_intents:
        return {
            "treatment_fills_attempted": 0,
            "matched_pairs_built": 0,
            "unmatched_treatment_count": 0,
            "control_complete_fills": 0,
            "control_canceled_or_censored": 0,
            "pairs": (),
            "control_trades": (),
        }

    built = build_matched_non_crowded_controls(
        treatment_intents,
        tapes,
        window_start_ms=window.start_ms,
        window_end_ms=window.end_ms,
        spec=spec,
        instruments=instruments,
        cost_model=base_config.costs,
    )
    if not built.control_decisions:
        return {
            "treatment_fills_attempted": len(treatment_intents),
            "matched_pairs_built": 0,
            "unmatched_treatment_count": len(built.unmatched_treatment_ids),
            "control_complete_fills": 0,
            "control_canceled_or_censored": 0,
            "pairs": (),
            "control_trades": (),
        }

    # Partition control decisions per symbol into non-colliding waves separated by >= 120h + 15m
    # so exact 120h spacing never suffers artificial +5m entry-delay occupancy suppression.
    min_wave_gap_ms = spec.max_hold_ms + 3 * WIDTH_5M
    control_trades: list[Trade] = []
    by_sym: dict[str, list[Decision]] = defaultdict(list)
    for dec in built.control_decisions:
        by_sym[dec.symbol].append(dec)

    for sym, sym_decs in sorted(by_sym.items()):
        sym_decs.sort(key=lambda d: (d.decision_ms, d.episode_id or ""))
        waves: list[list[Decision]] = []
        wave_last_ms: list[int] = []
        for dec in sym_decs:
            placed = False
            for idx, last_ms in enumerate(wave_last_ms):
                if dec.decision_ms - last_ms >= min_wave_gap_ms:
                    waves[idx].append(dec)
                    wave_last_ms[idx] = dec.decision_ms
                    placed = True
                    break
            if not placed:
                waves.append([dec])
                wave_last_ms.append(dec.decision_ms)

        tape = tapes[sym]
        for wave_idx, wave_decs in enumerate(waves):
            prepared_ctrl = PreparedSignals(
                start_ms=window.start_ms,
                end_ms=window.end_ms,
                symbols=(sym,),
                spec_hash=digest([MATCHED_CONTROL_FAMILY, partition, sym, wave_idx]),
                decisions=tuple(wave_decs),
                warmup_bars=dict(N2_WARMUP_BARS),
            )
            # Early exit disabled on non-crowded controls so neutral funding doesn't exit at 24h
            ctrl_res = N2FundingCarrySimulator(
                base_config,
                spec=spec,
                censor_window_entries=True,
                early_exit_enabled=False,
            ).run((tape,), prepared=prepared_ctrl)
            for c_trade in ctrl_res.simulation.trades:
                if c_trade.closed_ms >= window.end_ms or c_trade.exits[-1].reason == "WINDOW_END":
                    raise ResearchError(
                        f"STRICT_COMPLETE_IN_WINDOW violated in matched non-crowded control "
                        f"({partition}/{sym})"
                    )
                control_trades.append(c_trade)

    control_trades.sort(
        key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms)
    )
    return {
        "treatment_fills_attempted": len(treatment_intents),
        "matched_pairs_built": len(built.pairs),
        "unmatched_treatment_count": len(built.unmatched_treatment_ids),
        "control_complete_fills": len(control_trades),
        "control_canceled_or_censored": len(built.control_decisions) - len(control_trades),
        "pairs": built.pairs,
        "control_trades": tuple(control_trades),
    }


@dataclass(frozen=True, slots=True)
class _N2PartitionRunBundle:
    partition: str
    window: Window
    scans_by_symbol: Mapping[str, _N2PartitionSymbolScan]
    sim_results_by_symbol: Mapping[str, N2SimulationResult]
    control_result: Mapping[str, Any]


@exact
def _aggregate_n2_partition_group(
    *,
    group_name: str,
    bundles: Sequence[_N2PartitionRunBundle],
    tapes: Mapping[str, MarketTape],
    symbols: Sequence[str],
    base_costs: CostModel,
    resamples: int,
    seed: int,
    trial_count_m_global: int,
) -> dict[str, Any]:
    """Aggregate complete N2 funnel, economics, 3-way attribution, stresses, MTM, CI & control."""
    all_trades_tagged: list[tuple[str, Trade]] = []
    all_early_events: list[EarlyExitEvent] = []
    all_precut_raw: list[PreCutOpportunityRecord] = []
    all_precut_debounced: list[PreCutOpportunityRecord] = []
    regime_bar_counts: dict[str, int] = defaultdict(int)

    funnel_totals: dict[str, int] = {
        "total_4h_bars": 0,
        "warmup_or_gap_rejected": 0,
        "missing_taker_flow_rejected": 0,
        "shock_state_f_rejected": 0,
        "non_shock_valid_4h_bars": 0,
        "funding_dislocation_short_bars": 0,
        "funding_dislocation_long_bars": 0,
        "flow_exhaustion_confirmed_bars": 0,
        "raw_executable_4h_bars": 0,
        "right_boundary_censored_4h_bars": 0,
        "precut_eligible_raw_4h_signals": 0,
    }
    censored_entries = 0
    canceled_entries = 0
    suppressed_entries = 0
    occupancy_suppressed = 0
    ambiguous_intrabar = 0
    data_gaps = 0

    ctrl_attempted = 0
    ctrl_pairs_built = 0
    ctrl_unmatched = 0
    ctrl_complete = 0
    ctrl_canceled = 0
    all_control_pairs: list[MatchedControlPair] = []
    all_control_trades: list[Trade] = []

    windows = tuple(b.window for b in bundles)

    for bundle in bundles:
        part_raw: list[PreCutOpportunityRecord] = []
        for sym in symbols:
            scan = bundle.scans_by_symbol[sym]
            n2_res = bundle.sim_results_by_symbol[sym]
            sim_res = n2_res.simulation

            for k, v in scan.funnel_stats.items():
                funnel_totals[k] += v
            for reg_k, reg_v in scan.regime_bar_counts.items():
                regime_bar_counts[reg_k] += reg_v
            part_raw.extend(scan.precut_raw_records)

            censored_entries += sim_res.censored_entry_count
            canceled_entries += sim_res.canceled_entry_count
            suppressed_entries += sim_res.suppressed_entry_count
            occupancy_suppressed += sim_res.occupancy_suppression_count
            ambiguous_intrabar += sim_res.ambiguous_intrabar_count
            data_gaps += sim_res.data_gap_count

            for tr in sim_res.trades:
                if tr.closed_ms >= bundle.window.end_ms or tr.exits[-1].reason == "WINDOW_END":
                    raise ResearchError(
                        f"STRICT_COMPLETE_IN_WINDOW violated in {group_name}/{bundle.partition}: "
                        f"closed_ms={tr.closed_ms}, end_ms={bundle.window.end_ms}, "
                        f"reason={tr.exits[-1].reason}"
                    )
                all_trades_tagged.append((bundle.partition, tr))
            all_early_events.extend(n2_res.early_exit_events)

        part_debounced = _debounce_per_symbol_120h(part_raw)
        all_precut_raw.extend(part_raw)
        all_precut_debounced.extend(part_debounced)

        ctrl = bundle.control_result
        ctrl_attempted += ctrl["treatment_fills_attempted"]
        ctrl_pairs_built += ctrl["matched_pairs_built"]
        ctrl_unmatched += ctrl["unmatched_treatment_count"]
        ctrl_complete += ctrl["control_complete_fills"]
        ctrl_canceled += ctrl["control_canceled_or_censored"]
        all_control_pairs.extend(ctrl["pairs"])
        all_control_trades.extend(ctrl["control_trades"])

    all_trades_tagged.sort(
        key=lambda item: (item[1].closed_ms, item[1].intent.entry.symbol, item[1].opened.time_ms)
    )
    primary_trades = tuple(tr for _, tr in all_trades_tagged)

    # Standalone after-cost economics (exact signed archived funding + 13 bps RT)
    primary_economics = summarize_r_distribution([tr.net_r for tr in primary_trades])
    holding_duration = compute_holding_duration_and_r_per_day(primary_trades)
    exit_breakdown = compute_n2_exit_reason_breakdown(primary_trades, all_early_events)

    # Exact 3-way PnL attribution (ALPHA-02) + carry-only vs price-only diagnostic
    agg_attr = compute_aggregate_attribution(primary_trades)
    carry_only_diag = compute_carry_only_diagnostic(
        primary_trades,
        base_costs=base_costs,
        favorable_funding_mult=D("0.5"),
        adverse_funding_mult=D("1.5"),
    )
    three_way_attribution = {
        "trade_count": agg_attr.trade_count,
        "total_price_r": agg_attr.total_price_r,
        "total_carry_r": agg_attr.total_carry_r,
        "total_friction_r": agg_attr.total_friction_r,
        "total_net_r": agg_attr.total_net_r,
        "mean_price_r": agg_attr.mean_price_r,
        "mean_carry_r": agg_attr.mean_carry_r,
        "mean_friction_r": agg_attr.mean_friction_r,
        "mean_net_r": agg_attr.mean_net_r,
        "total_price_pnl_usdt": agg_attr.total_price_pnl_usdt,
        "total_carry_pnl_usdt": agg_attr.total_carry_pnl_usdt,
        "total_friction_pnl_usdt": agg_attr.total_friction_pnl_usdt,
        "total_net_pnl_usdt": agg_attr.total_net_pnl_usdt,
        "total_favorable_funding_usdt": agg_attr.total_favorable_funding_usdt,
        "total_adverse_funding_usdt": agg_attr.total_adverse_funding_usdt,
        "total_funding_settlements": agg_attr.total_funding_settlements,
        "proxy_mark_settlements": agg_attr.proxy_mark_settlements,
        "identity_check_max_abs_err_r": (
            max(
                (
                    abs((r.price_r + r.carry_r + r.friction_r) - r.net_r)
                    for r in agg_attr.per_trade
                ),
                default=ZERO,
            )
        ),
        "carry_only_vs_price_only_diagnostic": canonical_value(carry_only_diag),
    }

    # Daily MTM vs Realized Portfolio Risk & DSR (M_global = 25)
    portfolio_risk = compute_n2_mtm_and_realized_portfolio_risk(
        primary_trades,
        tapes=tapes,
        windows=windows,
        initial_equity_r=DEFAULT_INITIAL_EQUITY_R,
        trial_count_m_global=trial_count_m_global,
    )

    # Stress Suite (fixed-episode exact repricing)
    one_decimal = D("1.0")

    def _build_stress_entry(
        *,
        label: str,
        fav_mult: Decimal,
        adv_mult: Decimal,
        fric_mult: Decimal = one_decimal,
        override_costs: CostModel | None = None,
    ) -> dict[str, Any]:
        rep = apply_carry_haircut_stress(
            primary_trades,
            base_costs=base_costs,
            favorable_funding_mult=fav_mult,
            adverse_funding_mult=adv_mult,
            friction_multiplier=fric_mult,
            override_costs=override_costs,
            label=label,
        )
        dist = summarize_r_distribution([row.stressed_net_r for row in rep.per_trade])
        return {
            "label": rep.label,
            "favorable_funding_mult": rep.favorable_funding_mult,
            "adverse_funding_mult": rep.adverse_funding_mult,
            "friction_multiplier": rep.friction_multiplier,
            "base_mean_net_r": rep.base_mean_net_r,
            "stressed_mean_price_r": rep.stressed_mean_price_r,
            "stressed_mean_carry_r": rep.stressed_mean_carry_r,
            "stressed_mean_friction_r": rep.stressed_mean_friction_r,
            "stressed_mean_net_r": rep.stressed_mean_net_r,
            "stressed_total_net_r": rep.stressed_total_net_r,
            **dist,
        }

    stress_suite = {
        "carry_haircut_0_5x_fav_1_5x_adv": _build_stress_entry(
            label="carry_haircut_0.5x_fav_1.5x_adv_base_13bps",
            fav_mult=D("0.5"),
            adv_mult=D("1.5"),
            fric_mult=D("1.0"),
        ),
        "friction_1_5x_base_carry": _build_stress_entry(
            label="friction_1.5x_19.5bps_1x_signed_carry",
            fav_mult=D("1.0"),
            adv_mult=D("1.0"),
            fric_mult=D("1.5"),
        ),
        "friction_1_5x_plus_carry_haircut": _build_stress_entry(
            label="friction_1.5x_plus_carry_haircut_0.5x_fav_1.5x_adv",
            fav_mult=D("0.5"),
            adv_mult=D("1.5"),
            fric_mult=D("1.5"),
        ),
        f"{TIER_3_ALL_TAKER_LABEL}_base_carry": _build_stress_entry(
            label="tier3_all_taker_18bps_1x_signed_carry",
            fav_mult=D("1.0"),
            adv_mult=D("1.0"),
            override_costs=N2_TIER3_COSTS,
        ),
        f"{TIER_3_ALL_TAKER_LABEL}_plus_carry_haircut": _build_stress_entry(
            label="tier3_all_taker_18bps_plus_carry_haircut_0.5x_fav_1.5x_adv",
            fav_mult=D("0.5"),
            adv_mult=D("1.5"),
            override_costs=N2_TIER3_COSTS,
        ),
    }

    # 120h-Gap Cluster Bootstrap (80% & 95% CIs)
    cluster_obs = [
        ClusterObservation(
            observation_id=tr.intent.entry.signal_id,
            cluster_id="UNASSIGNED",
            timestamp_ms=tr.intent.entry.decision_ms,
            net_r=tr.net_r,
            symbol=tr.intent.entry.symbol,
        )
        for tr in primary_trades
    ]
    bootstrap_120h = compute_dependence_bootstrap(
        cluster_obs,
        gap_hours=N2_PRIMARY_HORIZON_HOURS,
        resamples=resamples,
        seed=seed,
    )

    # Breakdowns: per-fold, per-symbol, LONG vs SHORT, LOSO, Top-3 concentration
    by_fold: dict[str, Any] = {}
    for bundle in bundles:
        f_trades = [tr for part, tr in all_trades_tagged if part == bundle.partition]
        by_fold[bundle.partition] = summarize_trades_with_attribution(f_trades)

    by_symbol: dict[str, Any] = {}
    for sym in symbols:
        s_trades = [tr for tr in primary_trades if tr.intent.entry.symbol == sym]
        by_symbol[sym] = summarize_trades_with_attribution(s_trades)

    by_direction: dict[str, Any] = {}
    for direction in ("LONG", "SHORT"):
        d_trades = [tr for tr in primary_trades if tr.intent.entry.direction == direction]
        by_direction[direction] = summarize_trades_with_attribution(d_trades)

    loso: dict[str, Any] = {}
    for omitted in symbols:
        sub_trades = [tr for tr in primary_trades if tr.intent.entry.symbol != omitted]
        loso[f"excl_{omitted}"] = summarize_trades_with_attribution(sub_trades)

    conc_rows = [
        (tr.intent.entry.signal_id, tr.intent.entry.symbol, tr.intent.entry.decision_ms, tr.net_r)
        for tr in primary_trades
    ]
    concentration = compute_top3_concentration(conc_rows)

    # Matched Non-Crowded Control Diagnostics (Two-Factor Isolation)
    comp = compare_treatment_vs_control(primary_trades, all_control_trades, all_control_pairs)
    treat_by_id = {
        tr.intent.entry.signal_id: compute_trade_attribution(tr) for tr in primary_trades
    }
    ctrl_by_id = {
        tr.intent.entry.signal_id: compute_trade_attribution(tr) for tr in all_control_trades
    }
    paired_total_inc_obs: list[ClusterObservation] = []
    paired_price_ex_funding_inc_obs: list[ClusterObservation] = []
    for pair in all_control_pairs:
        ta = treat_by_id.get(pair.treatment_signal_id)
        ca = ctrl_by_id.get(pair.control_signal_id)
        if ta is not None and ca is not None:
            paired_total_inc_obs.append(
                ClusterObservation(
                    observation_id=pair.treatment_signal_id,
                    cluster_id="UNASSIGNED",
                    timestamp_ms=pair.treatment_decision_ms,
                    net_r=ta.net_r - ca.net_r,
                    symbol=pair.symbol,
                )
            )
            paired_price_ex_funding_inc_obs.append(
                ClusterObservation(
                    observation_id=pair.treatment_signal_id,
                    cluster_id="UNASSIGNED",
                    timestamp_ms=pair.treatment_decision_ms,
                    net_r=(ta.price_r + ta.friction_r) - (ca.price_r + ca.friction_r),
                    symbol=pair.symbol,
                )
            )

    matched_control = {
        "matching_rule": (
            "1-to-1 causal nearest strictly prior non-crowded 4H bar in same partition & symbol "
            "(t_ctrl <= t_treat - 120h, |r_24h - 0.0001| < 0.00005, non-shock Router V3, "
            "disjoint >= 120h control windows, same direction, identical 3.0x ATR_14(1d) stop "
            "& 120h cap, +5m entry delay, Base 13 bps RT cost, exact signed archived funding)."
        ),
        "treatment_complete_fills": ctrl_attempted,
        "matched_pairs_built": ctrl_pairs_built,
        "unmatched_treatment_count": ctrl_unmatched,
        "control_complete_fills": ctrl_complete,
        "control_canceled_or_censored": ctrl_canceled,
        "matched_pair_coverage": ratio(D(comp.paired_trade_count), D(ctrl_attempted)),
        "comparison": canonical_value(comp),
        "total_net_r_increment_cluster_120h": compute_dependence_bootstrap(
            paired_total_inc_obs,
            gap_hours=N2_PRIMARY_HORIZON_HOURS,
            resamples=resamples,
            seed=seed,
        ),
        "price_only_ex_funding_increment_cluster_120h": compute_dependence_bootstrap(
            paired_price_ex_funding_inc_obs,
            gap_hours=N2_PRIMARY_HORIZON_HOURS,
            resamples=resamples,
            seed=seed,
        ),
    }

    # Complete Funnel
    funnel = {
        **funnel_totals,
        "regime_4h_bar_counts": dict(sorted(regime_bar_counts.items())),
        "precut_eligible_debounced_120h_opportunities": len(all_precut_debounced),
        "precut_debounced_clusters_120h": _count_120h_clusters(all_precut_debounced),
        "complete_fills": len(primary_trades),
        "fill_rate_vs_precut_raw_4h": ratio(
            D(len(primary_trades)), D(funnel_totals["precut_eligible_raw_4h_signals"])
        ),
        "fill_ratio_vs_precut_debounced_120h": ratio(
            D(len(primary_trades)), D(len(all_precut_debounced))
        ),
        "censored_window_boundary_entries": censored_entries,
        "canceled_delay_or_band_entries": canceled_entries,
        "suppressed_entries": suppressed_entries,
        "occupancy_suppressed_entries": occupancy_suppressed,
        "ambiguous_intrabar_conflicts": ambiguous_intrabar,
        "execution_data_gaps": data_gaps,
        "exit_reason_breakdown": exit_breakdown,
    }

    # Concise Per-Trade Audit Ledger
    per_trade_ledger = []
    for part_name, tr in all_trades_tagged:
        attr = compute_trade_attribution(tr)
        per_trade_ledger.append(
            {
                "partition": part_name,
                "symbol": attr.symbol,
                "signal_id": attr.signal_id,
                "direction": attr.direction,
                "regime": tr.intent.entry.regime,
                "decision_ms": tr.intent.entry.decision_ms,
                "opened_ms": attr.opened_ms,
                "closed_ms": attr.closed_ms,
                "hold_hours": D(attr.closed_ms - attr.opened_ms) / D(HOUR),
                "exit_reason": _canonical_exit_label(attr.exit_reason),
                "raw_exit_reason": attr.exit_reason,
                "price_r": attr.price_r,
                "carry_r": attr.carry_r,
                "friction_r": attr.friction_r,
                "net_r": attr.net_r,
                "funding_settlements": attr.funding_settlement_count,
                "proxy_mark_settlements": attr.proxy_mark_settlements,
            }
        )

    return {
        "partition_group": group_name,
        "partitions": [b.partition for b in bundles],
        "funnel": funnel,
        "primary_economics": primary_economics,
        "holding_duration_and_r_per_day": holding_duration,
        "three_way_attribution": three_way_attribution,
        "portfolio_risk_and_dsr": portfolio_risk,
        "stress_suite": stress_suite,
        "dependence_bootstrap": {
            "cluster_120h_gap": bootstrap_120h,
        },
        "robustness": {
            "by_fold": by_fold,
            "by_symbol": by_symbol,
            "by_direction": by_direction,
            "loso": loso,
            "top3_concentration": concentration,
        },
        "matched_non_crowded_control": matched_control,
        "per_trade_ledger": per_trade_ledger,
    }


# ---------------------------------------------------------------------------
# Pragmatic Exploratory Decision Policy (Evaluated Strictly on WF1-WF6 ONLY)
# ---------------------------------------------------------------------------


@exact
def evaluate_n2_decision_policy(wf_summary: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate the 3-tier Pragmatic Exploratory Decision Policy strictly on WF1-WF6 ONLY."""
    if wf_summary.get("partition_group") != "WF1-WF6":
        raise ResearchError(
            f"N2 decision policy must be evaluated strictly on 'WF1-WF6', "
            f"got {wf_summary.get('partition_group')!r}"
        )

    base_mean_r = wf_summary["primary_economics"]["mean_net_r"]
    marked_dd_r = wf_summary["portfolio_risk_and_dsr"]["marked_max_drawdown_r"]
    realized_dd_r = wf_summary["portfolio_risk_and_dsr"]["realized_max_drawdown_r"]
    carry_haircut_mean_r = wf_summary["stress_suite"]["carry_haircut_0_5x_fav_1_5x_adv"][
        "stressed_mean_net_r"
    ]
    mean_carry_r = wf_summary["three_way_attribution"]["mean_carry_r"]
    total_carry_r = wf_summary["three_way_attribution"]["total_carry_r"]

    by_symbol = wf_summary["robustness"]["by_symbol"]
    by_fold = wf_summary["robustness"]["by_fold"]
    loso = wf_summary["robustness"]["loso"]
    cluster_120h = wf_summary["dependence_bootstrap"]["cluster_120h_gap"]

    positive_symbols = sum(
        1 for row in by_symbol.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )
    active_symbols = sum(1 for row in by_symbol.values() if row["trade_count"] > 0)
    positive_folds = sum(
        1 for row in by_fold.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )
    active_folds = sum(1 for row in by_fold.values() if row["trade_count"] > 0)
    positive_loso = sum(
        1 for row in loso.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )

    # L2_PASS (SHADOW_ONLY ceiling) criteria
    p_base = base_mean_r is not None and base_mean_r >= L2_PASS_MIN_BASE_MEAN_R
    p_symbols = positive_symbols >= L2_PASS_MIN_POSITIVE_SYMBOLS
    p_dd = marked_dd_r is not None and marked_dd_r <= L2_PASS_MAX_MARKED_DD_R
    p_haircut = (
        carry_haircut_mean_r is not None and carry_haircut_mean_r > L2_PASS_MIN_CARRY_HAIRCUT_MEAN_R
    )
    l2_pass_all = p_base and p_symbols and p_dd and p_haircut

    # Hard L2_FAIL checks
    hard_fail_mean = base_mean_r is None or base_mean_r < EXPLORATORY_MIN_BASE_MEAN_R
    hard_fail_dd = marked_dd_r is None or marked_dd_r > EXPLORATORY_MAX_MARKED_DD_R

    # Exploratory Promising checks
    credible_positive_carry = (
        mean_carry_r is not None
        and mean_carry_r > ZERO
        and total_carry_r is not None
        and total_carry_r > ZERO
    )
    non_catastrophic_dd = marked_dd_r is not None and marked_dd_r <= EXPLORATORY_MAX_MARKED_DD_R
    in_exploratory_band = (
        base_mean_r is not None
        and EXPLORATORY_MIN_BASE_MEAN_R <= base_mean_r < L2_PASS_MIN_BASE_MEAN_R
    )
    ge_caveat_floor = base_mean_r is not None and base_mean_r >= EXPLORATORY_CAVEAT_MIN_BASE_MEAN_R
    exploratory_promising = (
        not l2_pass_all
        and not hard_fail_mean
        and not hard_fail_dd
        and (in_exploratory_band or ge_caveat_floor)
        and credible_positive_carry
        and non_catastrophic_dd
    )

    if l2_pass_all:
        verdict = N2_VERDICT_L2_PASS
        rationale = (
            "Cleared all L2_PASS thresholds on WF1-WF6: base mean net R >= +0.05R, "
            ">= 2/3 positive symbols, marked DD <= 15R, and positive under 0.5x/1.5x "
            "carry-haircut stress (capped at SHADOW_ONLY)."
        )
    elif exploratory_promising:
        verdict = N2_VERDICT_EXPLORATORY_PROMISING
        rationale = (
            "Positive WF1-WF6 net R >= +0.01R with credible positive carry and "
            "non-catastrophic marked DD <= 18R, but did not clear every L2_PASS criterion; "
            "eligible for limited prospective Shadow observation without overclaiming."
        )
    else:
        verdict = N2_VERDICT_L2_FAIL
        rationale = (
            "Failed pragmatic exploratory thresholds on WF1-WF6 (mean net R < +0.01R, "
            "severe marked DD > 18R, or absent credible positive carry); close cleanly "
            "with zero post-hoc tuning."
        )

    l2_pass_checks = {
        "base_mean_net_r_ge_0_05R": {
            "passed": p_base,
            "observed": base_mean_r,
            "threshold_min": L2_PASS_MIN_BASE_MEAN_R,
        },
        "positive_symbols_ge_2_of_3": {
            "passed": p_symbols,
            "observed": positive_symbols,
            "active_symbols": active_symbols,
            "total_symbols": len(by_symbol),
            "threshold_min": L2_PASS_MIN_POSITIVE_SYMBOLS,
        },
        "marked_max_drawdown_le_15R": {
            "passed": p_dd,
            "observed_marked_dd_r": marked_dd_r,
            "observed_realized_dd_r": realized_dd_r,
            "threshold_max": L2_PASS_MAX_MARKED_DD_R,
        },
        "carry_haircut_0_5x_1_5x_gt_0": {
            "passed": p_haircut,
            "observed": carry_haircut_mean_r,
            "threshold_gt": L2_PASS_MIN_CARRY_HAIRCUT_MEAN_R,
        },
    }
    failed_l2_pass = [k for k, v in l2_pass_checks.items() if not v["passed"]]

    return {
        "evaluated_partition_scope": "WF1-WF6",
        "dev_excluded_from_policy": True,
        "verdict": verdict,
        "rationale": rationale,
        "l2_pass": l2_pass_all,
        "exploratory_promising": exploratory_promising,
        "l2_fail": verdict == N2_VERDICT_L2_FAIL,
        "failed_l2_pass_criteria": failed_l2_pass,
        "l2_pass_checks": l2_pass_checks,
        "exploratory_checks": {
            "base_mean_net_r_ge_0_01R": not hard_fail_mean,
            "in_0_01R_to_0_05R_band": in_exploratory_band,
            "ge_0_02R_with_caveats": ge_caveat_floor,
            "credible_positive_carry": credible_positive_carry,
            "mean_carry_r": mean_carry_r,
            "total_carry_r": total_carry_r,
            "marked_dd_le_18R": non_catastrophic_dd,
            "marked_dd_r": marked_dd_r,
            "sparse_cluster_warning": cluster_120h["sparse_cluster_warning"],
            "cluster_count_K_120h": cluster_120h["cluster_count_K"],
        },
        "diagnostic_consistency": {
            "positive_wf_folds": positive_folds,
            "active_wf_folds": active_folds,
            "total_wf_folds": len(by_fold),
            "positive_symbols": positive_symbols,
            "active_symbols": active_symbols,
            "positive_loso_subsets": positive_loso,
            "total_loso_subsets": len(loso),
        },
    }


# ---------------------------------------------------------------------------
# End-to-End Runners (Tape-Based for Unit Tests + SQLite-Based Empirical)
# ---------------------------------------------------------------------------


@exact
def evaluate_n2_stage2a_from_tapes(
    *,
    tapes: Mapping[str, MarketTape],
    partition_windows: Mapping[str, Window],
    horizon_hours: int = N2_PRIMARY_HORIZON_HOURS,
    spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
    instruments: Mapping[str, InstrumentModel] = N2_CANONICAL_INSTRUMENTS,
    base_costs: CostModel = N2_BASE_COSTS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Track N2 120h Stage 2A evaluation on validated tapes with DEV & WF1-WF6 separated."""
    assert_primary_120h_arm_only(horizon_hours)
    if not isinstance(spec, N2FundingCarrySpec):
        raise ResearchError("Expected an N2FundingCarrySpec")
    if spec.max_hold_hours != N2_PRIMARY_HORIZON_HOURS:
        raise ResearchError("N2FundingCarrySpec max_hold_hours must be locked to 120")
    if spec.spec_sha256 != DEFAULT_N2_SPEC.spec_sha256:
        raise ResearchError(
            "STAGE2A_NO_TUNING_LOCK: spec must match frozen DEFAULT_N2_SPEC unchanged"
        )

    ordered_symbols = tuple(sorted(tapes.keys()))
    if not ordered_symbols:
        raise ResearchError("Expected non-empty symbol tapes")
    for sym in ordered_symbols:
        if sym not in instruments:
            raise ResearchError(f"Missing InstrumentModel geometry for symbol {sym!r}")
        if tapes[sym].oi:
            raise ResearchError(
                f"Track N2 is strictly OI-free (requires_oi=False); tape for {sym!r} must have empty oi"
            )

    for part_name, win in partition_windows.items():
        if "HOLDOUT" in part_name.upper():
            raise ResearchError(f"HOLDOUT_LOCKED: forbidden partition {part_name!r}")
        guard_research_window(win.start_ms, win.end_ms)

    def _run_partition(part_name: str, win: Window) -> _N2PartitionRunBundle:
        scans: dict[str, _N2PartitionSymbolScan] = {}
        sim_results: dict[str, N2SimulationResult] = {}
        part_trades: list[Trade] = []

        base_cfg = SimulationConfig(
            start_ms=win.start_ms,
            end_ms=win.end_ms,
            costs=base_costs,
            initial_equity_usdt=DEFAULT_INITIAL_EQUITY_USDT,
            intrabar_policy=CONSERVATIVE_STOP_FIRST,
            execution_mode=NEXT_BAR_OPEN,
            entry_delay_bars=1,  # +5m entry execution delay
            sizing_mode=FIXED_INITIAL_RISK,
            target_risk_usdt=DEFAULT_TARGET_RISK_USDT,
            funding_multiplier=D(1),
        )

        for sym in ordered_symbols:
            tape = tapes[sym]
            inst = instruments[sym]
            scan = _scan_n2_partition_symbol(
                partition=part_name,
                window=win,
                tape=tape,
                spec=spec,
                instrument=inst,
                cost_model=base_costs,
            )
            scans[sym] = scan
            n2_res = N2FundingCarrySimulator(
                base_cfg,
                spec=spec,
                censor_window_entries=True,
                early_exit_enabled=True,
                early_exit_delay_bars=spec.early_exit_delay_bars_5m,
            ).run((tape,), prepared=scan.prepared)
            sim_results[sym] = n2_res
            part_trades.extend(n2_res.simulation.trades)

        ctrl_res = _simulate_matched_controls_for_partition(
            partition=part_name,
            window=win,
            treatment_trades=part_trades,
            tapes=tapes,
            spec=spec,
            instruments=instruments,
            base_config=base_cfg,
        )
        return _N2PartitionRunBundle(
            partition=part_name,
            window=win,
            scans_by_symbol=MappingProxyType(scans),
            sim_results_by_symbol=MappingProxyType(sim_results),
            control_result=MappingProxyType(ctrl_res),
        )

    dev_bundles = (
        [_run_partition(DEV_PARTITION_NAME, partition_windows[DEV_PARTITION_NAME])]
        if DEV_PARTITION_NAME in partition_windows
        else []
    )
    wf_names_present = [name for name in WF_PARTITION_NAMES if name in partition_windows]
    wf_bundles = [_run_partition(name, partition_windows[name]) for name in wf_names_present]

    dev_summary = (
        _aggregate_n2_partition_group(
            group_name="DEV",
            bundles=dev_bundles,
            tapes=tapes,
            symbols=ordered_symbols,
            base_costs=base_costs,
            resamples=resamples,
            seed=seed,
            trial_count_m_global=M_GLOBAL_AFTER,
        )
        if dev_bundles
        else None
    )
    wf_summary = (
        _aggregate_n2_partition_group(
            group_name="WF1-WF6",
            bundles=wf_bundles,
            tapes=tapes,
            symbols=ordered_symbols,
            base_costs=base_costs,
            resamples=resamples,
            seed=seed,
            trial_count_m_global=M_GLOBAL_AFTER,
        )
        if wf_bundles
        else None
    )

    decision_policy = evaluate_n2_decision_policy(wf_summary) if wf_summary is not None else None

    payload: dict[str, Any] = {
        "schema_version": N2_STAGE2A_SCHEMA_VERSION,
        "task_id": N2_STAGE2A_TASK_ID,
        "governance": {
            "study_id": "TRACK_N2_STAGE2A",
            "strategy_id": N2_STRATEGY_ID,
            "mechanism_class": N2_MECHANISM_CLASS,
            "is_arbitrage": False,
            "requires_oi": False,
            "horizon_bucket": N2_HORIZON_BUCKET,
            "horizon_hours": N2_PRIMARY_HORIZON_HOURS,
            "evaluated_168h_arm": False,
            "spec_sha256": spec.spec_sha256,
            "m_global_baseline": M_GLOBAL_BASELINE,
            "m_global_before": M_GLOBAL_BEFORE,
            "trial_increment": TRIAL_INCREMENT,
            "m_global_after": M_GLOBAL_AFTER,
            "cumulative_dsr_increment_from_19": CUMULATIVE_DSR_INCREMENT,
            "holdout_status": "LOCKED",
            "holdout_reads": 0,
            "oi_rows_read": 0,
            "trade_mode": "DISABLED",
            "b2_status": "FROZEN",
            "s9_status": "DEFAULT_OFF",
            "governance_ceiling": "SHADOW_ONLY",
            "dev_wf_strictly_separated": True,
            "window_boundary_policy": "STRICT_COMPLETE_IN_WINDOW",
            "purge_embargo_hours": N2_PURGE_EMBARGO_HOURS,
            "replay_mode": REPLAY_FIDELITY_BAR_MODELED,
            "observed_l2_execution": False,
            "replay_fidelity_disclosure": REPLAY_FIDELITY_DISCLOSURE,
        },
        "execution_spec": {
            "universe": list(ordered_symbols),
            "instruments": {
                sym: {
                    "tick": instruments[sym].tick,
                    "lot_step": instruments[sym].lot_step,
                }
                for sym in ordered_symbols
            },
            "base_cost_model": {
                "taker_fee": base_costs.taker_fee,
                "entry_slippage_bps": base_costs.entry_slippage_bps,
                "exit_slippage_bps": base_costs.exit_slippage_bps,
                "round_trip_bps": (
                    (base_costs.taker_fee * BPS + base_costs.entry_slippage_bps)
                    + (base_costs.taker_fee * BPS + base_costs.exit_slippage_bps)
                ),
                "entry_liquidity": base_costs.entry_liquidity,
                "target_liquidity": base_costs.target_liquidity,
                "exit_liquidity": base_costs.exit_liquidity,
                "funding_basis": "EXACT_SIGNED_ARCHIVED_FUNDING_CASHFLOW",
                "intrabar_policy": CONSERVATIVE_STOP_FIRST,
                "entry_delay_bars": 1,
                "entry_delay_minutes": 5,
                "early_exit_policy": "CAUSAL_4H_CLOSE_NEXT_5M_OPEN_ALPHA02",
                "early_exit_delay_bars": spec.early_exit_delay_bars_5m,
                "early_exit_min_hold_hours": spec.early_exit_min_hold_hours,
                "catastrophe_stop_atr_1d_mult": spec.catastrophe_stop_atr_1d_mult,
            },
            "partition_windows_ms": {
                name: {"start_ms": win.start_ms, "end_ms": win.end_ms}
                for name, win in partition_windows.items()
            },
        },
        "provenance": dict(provenance or {}),
        "dev": dev_summary,
        "wf1_wf6": wf_summary,
        "decision_policy": decision_policy,
    }
    canon = canonical_value(payload)
    canon["report_sha256"] = domain_digest(N2_STAGE2A_REPORT_DOMAIN, canon)
    return canon


def run_n2_stage2a_empirical(
    *,
    db_path: str | Path = DEFAULT_DEV_SQLITE_PATH,
    horizon_hours: int = N2_PRIMARY_HORIZON_HOURS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    output_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the full Track N2 120h Stage 2A empirical study against read-only DEV_ONLY SQLite."""
    assert_primary_120h_arm_only(horizon_hours)
    loaded = load_n2_dev_only_tapes(db_path=db_path, symbols=DEFAULT_UNIVERSE)
    windows = n2_canonical_partition_windows(purge_embargo_hours=N2_PURGE_EMBARGO_HOURS)
    provenance = {
        "db_path": loaded.db_path,
        "sqlite_open_mode": "mode=ro&immutable=1",
        "store_role": loaded.store_role,
        "store_end_ms": loaded.store_end_ms,
        "holdout_cutoff_iso": HOLDOUT_START_ISO,
        "holdout_reads": loaded.holdout_reads,
        "oi_rows_read": loaded.oi_rows_read,
        "max_observed_available_ms": loaded.max_observed_available_ms,
        "row_counts_by_symbol": {
            sym: dict(counts) for sym, counts in loaded.row_counts_by_symbol.items()
        },
    }
    report = evaluate_n2_stage2a_from_tapes(
        tapes=loaded.tapes,
        partition_windows=windows,
        horizon_hours=horizon_hours,
        spec=DEFAULT_N2_SPEC,
        instruments=N2_CANONICAL_INSTRUMENTS,
        base_costs=N2_BASE_COSTS,
        resamples=resamples,
        seed=seed,
        provenance=provenance,
    )
    if output_json_path is not None:
        out_path = Path(output_json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


__all__ = [
    "ALL_PARTITION_NAMES",
    "CUMULATIVE_DSR_INCREMENT",
    "DEFAULT_BOOTSTRAP_RESAMPLES",
    "DEFAULT_BOOTSTRAP_SEED",
    "DEFAULT_DEV_SQLITE_PATH",
    "DEFAULT_INITIAL_EQUITY_R",
    "DEFAULT_INITIAL_EQUITY_USDT",
    "DEFAULT_TARGET_RISK_USDT",
    "DEFAULT_UNIVERSE",
    "DEV_PARTITION_NAME",
    "EXIT_LABEL_FUNDING_NORM",
    "EXIT_LABEL_HARD_STOP",
    "EXIT_LABEL_TIME_120H",
    "EXIT_LABEL_WINDOW_END",
    "EXPLORATORY_CAVEAT_MIN_BASE_MEAN_R",
    "EXPLORATORY_MAX_MARKED_DD_R",
    "EXPLORATORY_MIN_BASE_MEAN_R",
    "HOLDOUT_START_ISO",
    "HOLDOUT_START_MS",
    "L2_PASS_MAX_MARKED_DD_R",
    "L2_PASS_MIN_BASE_MEAN_R",
    "L2_PASS_MIN_CARRY_HAIRCUT_MEAN_R",
    "L2_PASS_MIN_POSITIVE_SYMBOLS",
    "M_GLOBAL_AFTER",
    "M_GLOBAL_BASELINE",
    "M_GLOBAL_BEFORE",
    "N2_PRIMARY_HORIZON_HOURS",
    "N2_PURGE_EMBARGO_HOURS",
    "N2_STAGE2A_REPORT_DOMAIN",
    "N2_STAGE2A_SCHEMA_VERSION",
    "N2_STAGE2A_TASK_ID",
    "N2_VERDICT_EXPLORATORY_PROMISING",
    "N2_VERDICT_L2_FAIL",
    "N2_VERDICT_L2_PASS",
    "TRIAL_INCREMENT",
    "WF_PARTITION_NAMES",
    "LoadedN2DevDataset",
    "assert_n2_dev_only_sqlite_path",
    "assert_primary_120h_arm_only",
    "compute_cvar_05",
    "compute_dependence_bootstrap",
    "compute_holding_duration_and_r_per_day",
    "compute_n2_exit_reason_breakdown",
    "compute_n2_mtm_and_realized_portfolio_risk",
    "compute_top3_concentration",
    "evaluate_n2_decision_policy",
    "evaluate_n2_stage2a_from_tapes",
    "load_n2_dev_only_tapes",
    "run_n2_stage2a_empirical",
    "summarize_r_distribution",
    "summarize_trades_with_attribution",
]
