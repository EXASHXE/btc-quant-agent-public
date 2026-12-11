"""QUANT v1.5 — Trial #32 Orthogonal Candidate Readiness, Outcome-Blind Orthogonality & Simulator Prep.

Strictly offline engineering, synthetic verification, and outcome-blind pre-cut screening:
- ``trials_spent = 0`` (``M_global = 31`` unchanged, ``DSR_INCREMENT = 0``)
- ``outcome_prices_read = 0`` (ZERO forward returns, ZERO PnL, ZERO 5m bar reads during screening)
- ``HOLDOUT = LOCKED`` (``holdout_reads = 0``, ``oi_rows_read = 0``)

Components:
1. **Outcome-Blind Head-to-Head Orthogonality & Stop-Floor Diagnostic:**
   Compares ``VOL_COMP_FLOW_RELEASE_V1`` (plus its matched price-breakout control
   ``VOL_COMP_BREAKOUT_NO_COIL_FLOW_CONTROL_V1``) against ``S02-V2`` raw, ``S02-V2``
   corridor-gated, and ``S02-V2-ATR-FLOOR`` (``d_stop = max(d_stop_structural, 2.0 * ATR_14(4h))``)
   strictly on pre-cut signal breadth, Goldilocks ``[260, 800] bps`` corridor survival, causal
   invariance, and firing-time / holding-interval orthogonality vs Trial #31
   (``CROWDING_EXHAUSTION_SWING_REV_V1``) and Trial #30 (``FLOW_VOL_TREND_V1``).
2. **Trial #32 Candidate Simulator & Matched Comparator (``VolCompFlowReleaseSimulator``):**
   Self-contained exact-Decimal causal single-symbol simulator for ``VOL_COMP_FLOW_RELEASE_V1``
   and its matched control ``VOL_COMP_BREAKOUT_NO_COIL_FLOW_CONTROL_V1`` (``0`` extra trials):
   - ``+5m`` delayed open (``NEXT_BAR_OPEN``, ``entry_delay_bars = 1``), unthrottled ``1.0R``
     fixed initial risk, max 1 open position per symbol, explicit fail-closed ``CANONICAL_INSTRUMENTS``.
   - ``FLOW`` V2 / Trial #31 aligned ``ChronologicalFundingCursor`` event-crossing funding
     accounting (``FLOW_V2_OPEN_EXIT_BEFORE_FUNDING_V1``) and ``CONSERVATIVE_STOP_FIRST``.
   - Unambiguous ``SIMPLE_CHANDELIER_7D_V1`` exit semantics: initial ``2.5 * ATR_14(4h)`` stop,
     causal 4H-close Chandelier trailing stop (activates once ``MFE >= 1.0R``, ratchets monotonically
     on finalized 4H closes effective strictly next 5m open), ``168h`` (``7d``) max-hold cap.
   - ``SWING_MACRO_CONTIGUOUS`` ``168h`` outer-wall purge (``532d`` entry window inside ``546d``
     OOS ``[2024-11-01, 2026-05-01)`` -> ``WINDOW_END = 0`` by construction).
3. **Standardized ``daily_marked_sharpe_summary.json`` Builder & V2 9/9 + 5/5 Gate Evaluator:**
   Wired to the verified Trial #30 & Trial #31 compatible native Sharpes so Trial #32 computes
   real Bailey–López de Prado DSR at ``M_global = 32`` upon authorized empirical execution.
"""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import NormalDist
from typing import Any, Self

from quant_research.strategy_lab.regime_router_v3 import WARMUP_V3, RegimeStateV3

from ._common import DAY, HOUR, ZERO, D, ResearchError, decimal, exact
from .baseline_b2 import InstrumentModel
from .causal import atr_series, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill
from .crowding_exhaustion_rev import (
    CANONICAL_INSTRUMENTS,
    CROWDING_FUNDING_EXIT_PRIORITY_V2,
    CROWDING_REV_1_5X_FRICTION_COSTS,
    CROWDING_REV_BASE_COSTS,
    CROWDING_REV_TIER3_COSTS,
    DAILY_MARKED_SHARPE_SCHEMA_VERSION,
    DAILY_RETURN_BASIS,
    DAILY_RETURN_UNITS,
    DEFAULT_COST_BASIS,
    DSR_STATUS_COMPUTED,
    DSR_STATUS_UNAVAILABLE,
    ChronologicalFundingCursor,
    DailyMtmRow,
    canonical_daily_returns_sha256,
    canonical_decimal_str,
    compute_daily_drawdowns_r,
    instrument_for_symbol,
    summarize_daily_activity,
)
from .data_store import MarketTape, _decode
from .dsr_summary_backfill import (
    AuxiliarySensitivityDsrPool,
    PrimaryNativeDsrPool,
    verify_and_load_bound_native_sharpe_pool,
)
from .flow_vol_trend import (
    DEFAULT_DEV_SQLITE_PATH,
    FLOW_TREND_UNIVERSE,
    HOLDOUT_START_MS,
    L1_MIN_ACTIVE_14D_BLOCKS,
    L1_MIN_ACTIVE_QUARTERS,
    L1_MIN_ACTIVE_SYMBOLS,
    L1_MIN_OPPORTUNITIES_PRAGMATIC,
    STOP_CORRIDOR_MAX_BPS,
    STOP_CORRIDOR_MIN_BPS,
    WARMUP_START_MS,
    WIDTH_4H,
    WIDTH_5M,
    FlowVolTrendConfig,
    SwingMacroContiguousPlan,
    _check_causal_visibility,
    _is_contiguous_tail,
    _open_readonly_dev_sqlite,
    evaluate_flow_vol_trend_signal,
    evaluate_router_v3_state,
    swing_macro_contiguous_plan,
    verify_swing_macro_entry_boundary,
)
from .interfaces import StrategySpec
from .metrics import deflated_sharpe_ratio, sharpe_profile
from .records import Funding, Kline, MarketSlice
from .s02_v2_comparator import (
    S02_V2_ATR_FLOOR_STRATEGY_ID,
    S02V2CausalStopFloorSpec,
    build_s02_v2_causal_stop_floor_spec,
)
from .sci05_alpha_candidates import (
    CR_MAX_HOLD_HOURS,
    S02_V2_MAX_HOLD_HOURS,
    S02_V2_STRATEGY_ID,
    VC_ATR_PERIOD_4H,
    VC_BB_PERIOD_4H,
    VC_COMP_LOOKBACK_4H,
    VC_COMP_QUANTILE,
    VC_DONCHIAN_LOOKBACK_4H,
    VC_MAX_HOLD_HOURS,
    VC_STOP_ATR_MULT,
    VC_TBI_4H_THRESHOLD,
    VC_TR_EXPANSION_MULT,
    VOL_COMP_STRATEGY_ID,
    CandidateSignalEvaluation,
    CrowdingExhaustionRevConfig,
    S02V2AuditConfig,
    VolCompFlowReleaseConfig,
    _debounce_event_dicts,
    _summarize_stops,
    _verify_candidate_causal_invariance,
    build_crowding_exhaustion_rev_spec,
    build_s02_v2_spec,
    build_vol_comp_flow_release_spec,
    compute_bb_width_series,
    compute_precut_interval_orthogonality,
    compute_tbi_4h,
    compute_true_range,
    evaluate_crowding_exhaustion_rev_signal,
    evaluate_s02_v2_signal,
    evaluate_vol_comp_flow_release_signal,
)
from .simulator import CONSERVATIVE_STOP_FIRST, SimulationDataGap
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Identity, Governance Constants & Prior Native DSR Sharpes (Trials #30, #31)
# ---------------------------------------------------------------------------

TRIAL32_PREP_SCHEMA_VERSION = "QUANT_RESEARCH_TRIAL32_CANDIDATE_PREP_V1"
TRIAL32_SCREEN_SCHEMA_VERSION = "QUANT_RESEARCH_TRIAL32_ORTHOGONALITY_SCREEN_V1"
VOL_COMP_CONTROL_ID = "VOL_COMP_BREAKOUT_NO_COIL_FLOW_CONTROL_V1"
VOL_COMP_SIM_VERSION = "1"
VOL_COMP_LOCKED_SIGNAL_SPEC_HASH = (
    "ad10257b32a868ab71f68d6d33896a0a1dd1a549fa73e0ee484e305b6c0e9fda"
)
VOL_COMP_EXIT_MODE = "SIMPLE_CHANDELIER_7D_V1"

VC_DEFAULT_ENTRY_DELAY_BARS = 1
VC_DEFAULT_TRAIL_ACTIVATE_MFE_R = D("1.0")
VC_DEFAULT_TRAIL_ATR_MULT = D("2.5")
_DEFAULT_UNIT_RISK_USDT = D("100")
_DEFAULT_FUNDING_MULT = D("1")
_DEFAULT_INITIAL_EQUITY_R = D("100")
_DEFAULT_CONSERVATION_TOL = D("1e-12")

# Reference constants retained solely for audit documentation; primary DSR MUST use
# cryptographically verified PrimaryNativeDsrPool (S2-F03).
PRIOR_NATIVE_TRIAL30_SHARPE = D("-0.01533891610212769574563008850654764351054")
PRIOR_NATIVE_TRIAL31_SHARPE = D("0.02680402499958785700400208505650148397173")
PRIOR_RECONSTRUCTED_TRIAL20_SHARPE = D("-0.03213578731664922200543339840677681570411")

PRIOR_NATIVE_SHARPES_FOR_TRIAL32: tuple[Decimal, ...] = (
    PRIOR_NATIVE_TRIAL30_SHARPE,
    PRIOR_NATIVE_TRIAL31_SHARPE,
)
PRIOR_SENSITIVITY_SHARPES_FOR_TRIAL32: tuple[Decimal, ...] = (
    PRIOR_NATIVE_TRIAL30_SHARPE,
    PRIOR_NATIVE_TRIAL31_SHARPE,
    PRIOR_RECONSTRUCTED_TRIAL20_SHARPE,
)

# Conservative Base / Stress Cost Models (exact parity with Trial #30 & Trial #31)
TRIAL32_BASE_COSTS = CROWDING_REV_BASE_COSTS
TRIAL32_1_5X_FRICTION_COSTS = CROWDING_REV_1_5X_FRICTION_COSTS
TRIAL32_TIER3_COSTS = CROWDING_REV_TIER3_COSTS
TRIAL32_2_0X_FRICTION_COSTS = CostModel(
    maker_fee=D("0.0004"),
    taker_fee=D("0.0010"),
    entry_slippage_bps=D("3.0"),
    exit_slippage_bps=D("3.0"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# Locked V2 Disposition Thresholds (exact parity with Trial #31 V2 Preregistration)
DISPOSITION_L2_PASS = "L2_PASS"
DISPOSITION_EXPLORATORY_PROMISING = "EXPLORATORY_PROMISING"
DISPOSITION_L2_FAIL = "L2_FAIL / NO_STRATEGY_CHANGE"

L2_PASS_MIN_BASE_MEAN_R = D("0.05")
L2_PASS_MIN_POSITIVE_QUARTERS = 4
L2_PASS_MIN_POSITIVE_SYMBOLS = 2
L2_PASS_MIN_POSITIVE_LOSO = 2
L2_PASS_MAX_MTM_DD_R = D("12")

EXPLORATORY_MIN_BASE_MEAN_R = D("0.02")
EXPLORATORY_MIN_POSITIVE_QUARTERS = 4
EXPLORATORY_MIN_POSITIVE_SYMBOLS = 2
EXPLORATORY_MAX_MTM_DD_R = D("15")


# ---------------------------------------------------------------------------
# S2-F01: Explicit Exit-Reason Taxonomy & Parameterized Daily MTM Builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExitReasonTaxonomy:
    """Explicit fail-closed phase classification for all strategy exit reasons (S2-F01)."""

    name: str
    open_phase_exit_reasons: frozenset[str]
    close_phase_exit_reasons: frozenset[str]
    time_exit_reasons: frozenset[str]

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ResearchError("ExitReasonTaxonomy name must be non-empty")
        overlap = self.open_phase_exit_reasons & self.close_phase_exit_reasons
        if overlap:
            raise ResearchError(
                f"ExitReasonTaxonomy {self.name!r} has overlapping open/close exit reasons: "
                f"{sorted(overlap)}"
            )
        if not self.time_exit_reasons <= self.close_phase_exit_reasons:
            bad = sorted(self.time_exit_reasons - self.close_phase_exit_reasons)
            raise ResearchError(
                f"time_exit_reasons must be a subset of close_phase_exit_reasons; invalid: {bad}"
            )

    @property
    def all_exit_reasons(self) -> frozenset[str]:
        return self.open_phase_exit_reasons | self.close_phase_exit_reasons

    def is_close_phase(self, reason: str) -> bool:
        if reason in self.close_phase_exit_reasons:
            return True
        if reason in self.open_phase_exit_reasons:
            return False
        raise ResearchError(
            f"Unrecognized exit reason {reason!r} for taxonomy {self.name!r}; "
            f"allowed={sorted(self.all_exit_reasons)}"
        )

    def is_time_exit(self, reason: str) -> bool:
        if reason not in self.all_exit_reasons:
            raise ResearchError(
                f"Unrecognized exit reason {reason!r} for taxonomy {self.name!r}; "
                f"allowed={sorted(self.all_exit_reasons)}"
            )
        return reason in self.time_exit_reasons


VOL_COMP_EXIT_TAXONOMY = ExitReasonTaxonomy(
    name="VOL_COMP_FLOW_RELEASE_V1",
    open_phase_exit_reasons=frozenset({"HARD_GAP_STOP", "TRAIL_GAP_STOP"}),
    close_phase_exit_reasons=frozenset(
        {"HARD_STOP", "TRAIL_STOP", "HARD_TARGET", "TIME_EXIT_7D", "WINDOW_END"}
    ),
    time_exit_reasons=frozenset({"TIME_EXIT_7D", "WINDOW_END"}),
)

S02_V2_ATR_FLOOR_EXIT_TAXONOMY = ExitReasonTaxonomy(
    name="S02_V2_ATR_FLOOR_48H_V1",
    open_phase_exit_reasons=frozenset({"HARD_GAP_STOP"}),
    close_phase_exit_reasons=frozenset(
        {"HARD_STOP", "TARGET_TP1_1_5R", "TARGET_TP2_2_5R", "TIME_EXIT_48H", "WINDOW_END"}
    ),
    time_exit_reasons=frozenset({"TIME_EXIT_48H", "WINDOW_END"}),
)


@exact
def build_trial32_daily_mtm_series(
    results_by_symbol: Mapping[str, Any],
    tapes_by_symbol: Mapping[str, MarketTape],
    *,
    outer_window: Window,
    exit_taxonomy: ExitReasonTaxonomy,
    initial_equity_r: Decimal = _DEFAULT_INITIAL_EQUITY_R,
    required_symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
    conservation_tol: Decimal = _DEFAULT_CONSERVATION_TOL,
) -> tuple[DailyMtmRow, ...]:
    """Build parameterized, fail-closed equal-risk ``1.0R`` daily MTM & realized series (S2-F01).

    Guarantees:
    - Validates EVERY trade ``exit_reason`` and exit ``fill.reason`` against ``exit_taxonomy``
      (fail-closed ``ResearchError`` on any unknown reason).
    - Exact UTC midnight (``00:00:00Z``) phase booking:
      - Close-phase exits (e.g., ``TIME_EXIT_7D``, ``TIME_EXIT_48H``, ``HARD_STOP``,
        ``TRAIL_STOP``, ``HARD_TARGET``, ``TARGET_TP1_1_5R``, ``TARGET_TP2_2_5R``,
        ``WINDOW_END``) at exact ``00:00:00Z`` belong to UTC day ``(ts // DAY) - 1`` (the
        day whose ``23:55-00:00`` bar just closed).
      - Open-phase exits (e.g., ``HARD_GAP_STOP``, ``TRAIL_GAP_STOP``) at ``00:00:00Z``
        belong to the new UTC day ``ts // DAY``.
      - Simultaneous midnight time-exit funding (``fc.time_ms == trade.exit_ms`` when
        ``exit_taxonomy.is_time_exit(trade.exit_reason)``) books onto the same close-phase
        UTC day as the time-exit liquidation; continuing exact-open midnight funding books
        onto the new UTC day ``fc.time_ms // DAY``.
    - Supports both full-exit and staged partial-exit trades (marking strictly the remaining
      open quantity at each UTC day cut ``cut = (day + 1) * DAY``).
    - Enforces exact fail-closed MTM conservation:
      ``|sum(daily_delta_r) - sum(trade.net_r)| <= conservation_tol`` and
      ``|realized_cum_r[-1] - sum(trade.net_r)| <= conservation_tol``.
    """
    if not isinstance(exit_taxonomy, ExitReasonTaxonomy):
        raise ResearchError("exit_taxonomy must be an ExitReasonTaxonomy instance")
    init_eq = decimal(initial_equity_r)
    tol = decimal(conservation_tol)
    if init_eq <= ZERO or tol < ZERO:
        raise ResearchError("initial_equity_r must be positive and conservation_tol nonnegative")
    if outer_window.start_ms % DAY != 0 or outer_window.end_ms % DAY != 0:
        raise ResearchError("outer_window must align to UTC day boundaries for daily MTM grid")

    req_symbols = tuple(required_symbols)
    if not req_symbols or len(set(req_symbols)) != len(req_symbols):
        raise ResearchError("required_symbols must be a non-empty sequence of unique symbols")
    missing_results = sorted(set(req_symbols) - set(results_by_symbol.keys()))
    if missing_results:
        raise ResearchError(
            f"Incomplete universe in results_by_symbol; missing required symbols: {missing_results}"
        )
    all_symbols = sorted(set(req_symbols) | set(results_by_symbol.keys()))
    missing_tapes = sorted(set(all_symbols) - set(tapes_by_symbol.keys()))
    if missing_tapes:
        raise ResearchError(
            f"Incomplete universe in tapes_by_symbol; missing required symbols: {missing_tapes}"
        )

    daily_realized_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    unrealized_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    open_positions_at_close: dict[int, int] = defaultdict(int)
    had_position: dict[int, bool] = defaultdict(bool)
    had_booked_event: dict[int, bool] = defaultdict(bool)
    marks_cache: dict[tuple[str, int], Decimal] = {}

    first_day = outer_window.start_ms // DAY
    last_day_excl = outer_window.end_ms // DAY
    last_day_incl = last_day_excl - 1
    total_trade_net_r = ZERO

    def _book_day(ts_ms: int, *, close_phase: bool = False) -> int:
        day = (ts_ms // DAY - 1) if (close_phase and ts_ms % DAY == 0) else (ts_ms // DAY)
        if day < first_day or day > last_day_incl:
            raise ResearchError(
                f"Booked event timestamp {ts_ms} (day {day}, close_phase={close_phase}) "
                f"lies outside outer_window [{first_day}, {last_day_incl}]"
            )
        return day

    for sym in all_symbols:
        res = results_by_symbol[sym]
        tape = tapes_by_symbol[sym]
        if res.symbol != sym or tape.symbol != sym:
            raise ResearchError(
                f"Symbol mismatch in MTM inputs for {sym!r}: "
                f"result.symbol={res.symbol!r}, tape.symbol={tape.symbol!r}"
            )
        bars_5m = tape.bars.get("5m", ())
        day_cut_bars: dict[int, Kline] = {
            bar.close_ms: bar
            for bar in bars_5m
            if bar.close_ms % DAY == 0
            and bar.open_ms == bar.close_ms - WIDTH_5M
            and bar.available_ms <= bar.close_ms
        }
        for day in range(first_day, last_day_excl):
            cut = (day + 1) * DAY
            mark_bar = day_cut_bars.get(cut)
            if mark_bar is None:
                raise SimulationDataGap(
                    f"Missing finalized 23:55-00:00 UTC 5m day-cut mark for {sym} at cut {cut}"
                )
            marks_cache[(sym, day)] = mark_bar.close

        for trade in res.trades:
            if trade.symbol != sym:
                raise ResearchError(
                    f"Trade symbol {trade.symbol!r} does not match result key {sym!r}"
                )
            # Fail-closed validate trade exit reason and every exit fill reason against taxonomy
            exit_is_close_phase = exit_taxonomy.is_close_phase(trade.exit_reason)
            is_time_exit = exit_taxonomy.is_time_exit(trade.exit_reason)

            total_trade_net_r += trade.net_r
            sign = 1 if trade.direction == "LONG" else -1
            denom_r = trade.initial_quantity * trade.risk_per_base
            entry_fill = trade.fills[0]
            start_day = _book_day(entry_fill.time_ms, close_phase=False)
            daily_realized_r[start_day] += -entry_fill.fee / denom_r
            had_booked_event[start_day] = True

            for fc in trade.funding:
                fc_close_phase = is_time_exit and fc.time_ms == trade.exit_ms
                fc_day = _book_day(fc.time_ms, close_phase=fc_close_phase)
                daily_realized_r[fc_day] += fc.cashflow / denom_r
                had_booked_event[fc_day] = True

            exit_day_qty_closed: dict[int, Decimal] = defaultdict(lambda: ZERO)
            total_exited_qty = ZERO
            for ex in trade.fills[1:]:
                ex_close_phase = exit_taxonomy.is_close_phase(ex.reason)
                ex_day = _book_day(ex.time_ms, close_phase=ex_close_phase)
                pnl_usdt = sign * (ex.price - entry_fill.price) * ex.quantity - ex.fee
                daily_realized_r[ex_day] += pnl_usdt / denom_r
                had_booked_event[ex_day] = True
                exit_day_qty_closed[ex_day] += ex.quantity
                total_exited_qty += ex.quantity

            if abs(total_exited_qty - trade.initial_quantity) > D("1e-12"):
                raise ResearchError(
                    f"Trade exit quantity mismatch for {sym}: "
                    f"exited={total_exited_qty}, initial={trade.initial_quantity}"
                )

            end_day = _book_day(trade.exit_ms, close_phase=exit_is_close_phase)
            for day in range(start_day, end_day + 1):
                had_position[day] = True

            remaining_qty = trade.initial_quantity
            for day in range(start_day, end_day):
                remaining_qty -= exit_day_qty_closed[day]
                if remaining_qty > ZERO:
                    mark_px = marks_cache[(sym, day)]
                    unrealized_r[day] += (
                        sign * remaining_qty * (mark_px - entry_fill.price) / denom_r
                    )
                    open_positions_at_close[day] += 1

    cum_realized = ZERO
    prev_equity = init_eq
    peak_equity = init_eq
    peak_realized_equity = init_eq
    rows: list[DailyMtmRow] = []
    for day in range(first_day, last_day_excl):
        cum_realized += daily_realized_r[day]
        realized_equity = init_eq + cum_realized
        peak_realized_equity = max(peak_realized_equity, realized_equity)
        unr = unrealized_r[day]
        equity = realized_equity + unr
        delta_r = equity - prev_equity
        peak_equity = max(peak_equity, equity)
        rows.append(
            DailyMtmRow(
                day_index=day,
                day_start_ms=day * DAY,
                cutoff_ms_exclusive=(day + 1) * DAY,
                realized_cum_r=cum_realized,
                realized_equity_r=realized_equity,
                unrealized_r=unr,
                equity_r=equity,
                daily_delta_r=delta_r,
                daily_return=delta_r / init_eq,
                drawdown_r=peak_equity - equity,
                realized_drawdown_r=peak_realized_equity - realized_equity,
                open_positions_at_close=open_positions_at_close[day],
                had_position=had_position[day],
                had_booked_event=had_booked_event[day],
            )
        )
        prev_equity = equity

    # Built-in fail-closed MTM conservation verification
    sum_mtm = sum((r.daily_delta_r for r in rows), ZERO)
    realized_end = rows[-1].realized_cum_r
    if abs(sum_mtm - total_trade_net_r) > tol or abs(realized_end - total_trade_net_r) > tol:
        raise ResearchError(
            f"Daily MTM conservation violation ({exit_taxonomy.name}): "
            f"sum_mtm={sum_mtm}, realized_end={realized_end}, sum_trades={total_trade_net_r}"
        )
    if rows[-1].unrealized_r != ZERO:
        raise ResearchError(
            f"Non-zero terminal unrealized_r={rows[-1].unrealized_r} at outer_window end"
        )
    return tuple(rows)


# ---------------------------------------------------------------------------
# S2-F02: Live Reproducible SQLite Query-Provenance Instrumentation Guard
# ---------------------------------------------------------------------------

_ALLOWED_BLIND_TABLES = frozenset({"klines", "funding", "store_metadata", "sqlite_master"})
_PHYSICAL_DATA_TABLES = frozenset({"klines", "funding", "store_metadata"})
_FORBIDDEN_BLIND_TABLES = frozenset({"oi", "open_interest", "oi_bars", "oi_snapshots"})
_ALLOWED_READONLY_PRAGMAS = frozenset({"query_only", "table_info", "integrity_check"})
_ALLOWED_BLIND_FUNCTIONS = frozenset(
    {"lower", "upper", "abs", "coalesce", "ifnull", "nullif", "length"}
)
_ALLOWED_BLIND_FRAMES = frozenset({"1d", "4h", "1h"})
_ALLOWED_BLIND_COLUMNS: Mapping[str, frozenset[str]] = {
    "klines": frozenset(
        {
            "rowid",
            "symbol",
            "frame",
            "open_ms",
            "close_ms",
            "available_ms",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "trade_count",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "availability_basis",
        }
    ),
    "funding": frozenset(
        {
            "rowid",
            "symbol",
            "funding_time_ms",
            "available_ms",
            "rate",
            "interval_hours",
            "availability_basis",
            # mark_price is explicitly excluded/denied for outcome-blind screening!
        }
    ),
    "store_metadata": frozenset({"rowid", "key", "value"}),
    "sqlite_master": frozenset({"rowid", "type", "name", "tbl_name", "rootpage", "sql"}),
}
_REQUIRED_PROJECTION_COLUMNS: Mapping[str, frozenset[str]] = {
    "klines": frozenset({"frame", "available_ms"}),
    "funding": frozenset({"funding_time_ms", "available_ms"}),
}
_AUDIT_TIMESTAMP_COLUMNS = frozenset({"available_ms", "close_ms", "funding_time_ms"})
_FORBIDDEN_SQL_KEYWORDS = frozenset(
    {
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "JOIN",
        "NATURAL",
        "CROSS",
        "USING",
        "GROUP",
        "HAVING",
        "WINDOW",
        "OVER",
        "VALUES",
        "WITH",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "EXPLAIN",
        "RETURNING",
        "INTO",
    }
)
_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_SQL_5M_LITERAL_RE = re.compile(r"['\"]5m['\"]", re.IGNORECASE)
_SQL_OI_TOKEN_RE = re.compile(r"\b(?:oi|open_interest)\b", re.IGNORECASE)
_EPOCH_MS_LOWER_BOUND = 1_500_000_000_000  # 2017-07-14 UTC — distinguishes ms timestamps from small ints


@dataclass(frozen=True, slots=True)
class _ParsedBlindSelect:
    """Canonical structural parse of a single-table outcome-blind SELECT query."""

    table: str
    table_alias: str | None
    is_wildcard: bool
    projected_columns: tuple[str, ...]
    structural_sha256: str


def _tokenize_blind_sql(sql: str) -> list[tuple[str, str]]:
    """Tokenize SQL strictly, failing closed on comments, semicolons, NUL bytes, or bad quotes."""
    if not isinstance(sql, str) or not sql.strip():
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: empty or non-string SQL")
    if "\x00" in sql:
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: NUL byte forbidden in SQL")

    tokens: list[tuple[str, str]] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: SQL line comments are forbidden"
            )
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: SQL block comments are forbidden"
            )
        if ch == "*" and i + 1 < n and sql[i + 1] == "/":
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: SQL block comments are forbidden"
            )
        if ch == ";":
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: semicolons / multi-statement SQL forbidden"
            )
        if ch == "'":
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    closed = True
                    j += 1
                    break
                buf.append(sql[j])
                j += 1
            if not closed:
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: unterminated string literal"
                )
            tokens.append(("STRING", "".join(buf)))
            i = j
            continue
        if ch in ('"', "`"):
            quote = ch
            j = i + 1
            buf = []
            closed = False
            while j < n:
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        buf.append(quote)
                        j += 2
                        continue
                    closed = True
                    j += 1
                    break
                buf.append(sql[j])
                j += 1
            if not closed:
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: unterminated quoted identifier"
                )
            tokens.append(("IDENT", "".join(buf)))
            i = j
            continue
        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: unterminated bracket identifier"
                )
            tokens.append(("IDENT", sql[i + 1 : end]))
            i = end + 1
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isdigit() or sql[j] == "."):
                j += 1
            tokens.append(("NUMBER", sql[i:j]))
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            tokens.append(("WORD", sql[i:j]))
            i = j
            continue
        if i + 1 < n and sql[i : i + 2] in ("<=", ">=", "<>", "!=", "||"):
            tokens.append(("PUNCT", sql[i : i + 2]))
            i += 2
            continue
        tokens.append(("PUNCT", ch))
        i += 1
    return tokens


def _parse_blind_select_sql(sql: str) -> _ParsedBlindSelect | None:
    """Parse and validate a single-table outcome-blind SELECT query fail-closed.

    Returns ``None`` for non-SELECT statements (e.g., DML/DDL) so the SQLite authorizer
    denies them with ``FORBIDDEN_BLIND_SCREEN_AUTHORIZER_DENIED``. Rejects CTEs, subqueries,
    compounds, joins, aggregates, expressions, literals, aliases, and duplicate projections.
    """
    tokens = _tokenize_blind_sql(sql)
    if not tokens:
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: empty SQL")

    first_kind, first_val = tokens[0]
    if first_kind == "WORD" and first_val.upper() == "WITH":
        raise ResearchError(
            "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: CTE / WITH queries are forbidden"
        )
    if first_kind != "WORD" or first_val.upper() != "SELECT":
        return None

    select_count = 0
    paren_depth = 0
    from_indices: list[int] = []
    for idx, (kind, val) in enumerate(tokens):
        if kind == "PUNCT":
            if val == "(":
                paren_depth += 1
            elif val == ")":
                paren_depth -= 1
                if paren_depth < 0:
                    raise ResearchError(
                        "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: unbalanced SQL parentheses"
                    )
            elif val == "||":
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: string concatenation operator forbidden"
                )
        elif kind == "WORD":
            upper = val.upper()
            if upper == "SELECT":
                select_count += 1
                if select_count > 1:
                    raise ResearchError(
                        "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: nested subqueries are forbidden"
                    )
            elif upper in _FORBIDDEN_SQL_KEYWORDS:
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: forbidden SQL construct {upper!r}"
                )
            elif upper == "FROM" and paren_depth == 0:
                from_indices.append(idx)
    if paren_depth != 0:
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: unbalanced SQL parentheses")
    if len(from_indices) != 1:
        raise ResearchError(
            "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: query must have exactly one top-level FROM"
        )

    from_idx = from_indices[0]
    proj_tokens = tokens[1:from_idx]
    if proj_tokens and proj_tokens[0][0] == "WORD" and proj_tokens[0][1].upper() in ("DISTINCT", "ALL"):
        proj_tokens = proj_tokens[1:]
    if not proj_tokens:
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: empty SELECT projection")

    # Extract FROM clause up to WHERE / ORDER / LIMIT / OFFSET at paren depth 0.
    clause_end = len(tokens)
    depth = 0
    for idx in range(from_idx + 1, len(tokens)):
        kind, val = tokens[idx]
        if kind == "PUNCT":
            if val == "(":
                depth += 1
            elif val == ")":
                depth -= 1
        elif kind == "WORD" and depth == 0 and val.upper() in ("WHERE", "ORDER", "LIMIT", "OFFSET"):
            clause_end = idx
            break
    from_clause = tokens[from_idx + 1 : clause_end]
    if not from_clause:
        raise ResearchError("FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: missing table in FROM clause")

    if len(from_clause) >= 3 and from_clause[1] == ("PUNCT", "."):
        schema_tok = from_clause[0]
        if schema_tok[0] not in ("WORD", "IDENT") or schema_tok[1].lower() != "main":
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: non-main schema qualifier is forbidden"
            )
        table_tok = from_clause[2]
        rest = from_clause[3:]
    else:
        table_tok = from_clause[0]
        rest = from_clause[1:]

    if table_tok[0] not in ("WORD", "IDENT") or _IDENT_RE.fullmatch(table_tok[1]) is None:
        raise ResearchError(
            "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: FROM target must be a direct table name"
        )
    table_name = table_tok[1].lower()

    table_alias: str | None = None
    if not rest:
        table_alias = None
    elif (
        len(rest) == 1
        and rest[0][0] in ("WORD", "IDENT")
        and _IDENT_RE.fullmatch(rest[0][1]) is not None
    ):
        table_alias = rest[0][1].lower()
    elif (
        len(rest) == 2
        and rest[0][0] == "WORD"
        and rest[0][1].upper() == "AS"
        and rest[1][0] in ("WORD", "IDENT")
        and _IDENT_RE.fullmatch(rest[1][1]) is not None
    ):
        table_alias = rest[1][1].lower()
    else:
        raise ResearchError(
            "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: multi-table FROM, joins, and derived tables "
            "are forbidden"
        )

    # Strictly parse SELECT projection list: ONLY `*` (`table.*`) OR unique bare column refs.
    items: list[list[tuple[str, str]]] = [[]]
    for tok in proj_tokens:
        if tok == ("PUNCT", ","):
            items.append([])
        else:
            items[-1].append(tok)
    if any(not item for item in items):
        raise ResearchError(
            "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: malformed SELECT projection list"
        )

    allowed_quals = {table_name} | ({table_alias} if table_alias is not None else set())
    is_wildcard = False
    projected_columns: tuple[str, ...] = ()
    if len(items) == 1 and (
        items[0] == [("PUNCT", "*")]
        or (
            len(items[0]) == 3
            and items[0][0][0] in ("WORD", "IDENT")
            and items[0][0][1].lower() in allowed_quals
            and items[0][1] == ("PUNCT", ".")
            and items[0][2] == ("PUNCT", "*")
        )
    ):
        is_wildcard = True
    else:
        cols: list[str] = []
        seen_cols: set[str] = set()
        for item in items:
            if len(item) == 1:
                col_tok = item[0]
            elif len(item) == 3 and item[1] == ("PUNCT", "."):
                qual_tok, _, col_tok = item
                if qual_tok[0] not in ("WORD", "IDENT") or qual_tok[1].lower() not in allowed_quals:
                    raise ResearchError(
                        "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: invalid column qualifier in "
                        "SELECT projection"
                    )
            else:
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: fabricated, aliased, or "
                    "expression-based audit projections are forbidden"
                )
            if col_tok[0] not in ("WORD", "IDENT") or _IDENT_RE.fullmatch(col_tok[1]) is None:
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: projection item must be a bare "
                    "table column identifier"
                )
            col_lower = col_tok[1].lower()
            if col_lower in seen_cols:
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: duplicate projected column {col_lower!r}"
                )
            seen_cols.add(col_lower)
            cols.append(col_lower)
        projected_columns = tuple(cols)

    structural_digest = sha256(
        json.dumps(
            [table_name, is_wildcard, list(projected_columns), [[k, v] for k, v in tokens]],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return _ParsedBlindSelect(
        table=table_name,
        table_alias=table_alias,
        is_wildcard=is_wildcard,
        projected_columns=projected_columns,
        structural_sha256=structural_digest,
    )


class OutcomeBlindSQLiteGuard:
    """Self-owned immutable read-only SQLite guard with column-level authorizer (S2-F02).

    Replaces static literal read-counter claims AND closes statement-cache & projection bypasses:
    - MUST open and own its own immutable read-only SQLite connection (``mode=ro&immutable=1``,
      ``cached_statements=0``, ``PRAGMA trusted_schema=OFF``, ``PRAGMA query_only=ON``);
      externally passed raw ``sqlite3.Connection`` instances are rejected fail-closed.
    - Disables SQLite statement caching (``cached_statements=0``) and asserts live authorizer
      invocation on EVERY query execution so cached prepared statements can NEVER bypass
      table/column auditing.
    - Verifies at initialization that physical data tables (``klines``, ``funding``,
      ``store_metadata``) are genuine tables (not views or virtual tables) and that audit
      columns are non-generated physical columns, binding a ``schema_provenance_sha256``.
    - Installs ``sqlite3.Connection.set_authorizer`` enforcing both table-level AND
      column-level ``SQLITE_READ`` allowlists (explicitly denying ``oi``/``open_interest``,
      ``funding.mark_price``, non-allowlisted columns, non-``main`` schemas, writes, DDL,
      and ``ATTACH``).
    - Enforces strict single-table bare-column SELECT projections and cross-checks
      ``cur.description`` against SQLite authorizer column reads so fabricated/aliased/CTE/
      subquery/view projections fail closed.
    - Records every executed SQL statement, bound parameters, authorizer invocation count,
      structural provenance digest, accessed tables/columns, queried frames, row counts,
      and max observed timestamps into ``provenance_report()``.
    """

    def __init__(
        self,
        sqlite_path: Path | str,
        *,
        max_allowed_ms: int = HOLDOUT_START_MS,
        strict_less_than_cut: bool = True,
        allowed_frames: frozenset[str] = _ALLOWED_BLIND_FRAMES,
    ) -> None:
        if isinstance(sqlite_path, sqlite3.Connection):
            raise ResearchError(
                "FORBIDDEN_EXTERNAL_CONNECTION_BYPASS: OutcomeBlindSQLiteGuard must open and "
                "own its own immutable read-only SQLite connection; raw connections are rejected"
            )
        if not isinstance(sqlite_path, (Path, str)):
            raise ResearchError(
                f"sqlite_path must be a Path or str, got {type(sqlite_path).__name__}"
            )
        if type(max_allowed_ms) is not int or max_allowed_ms <= 0:
            raise ResearchError("max_allowed_ms must be a positive integer")
        if "5m" in allowed_frames:
            raise ResearchError("5m frame is strictly forbidden in OutcomeBlindSQLiteGuard")

        resolved = Path(sqlite_path).expanduser().resolve()
        if "holdout" in resolved.name.casefold():
            raise ResearchError(f"HOLDOUT_LOCKED: forbidden holdout filename rejected: {resolved}")
        if not resolved.exists() or not resolved.is_file():
            raise ResearchError(f"SQLite file not found: {resolved}")

        self.sqlite_path = str(resolved)
        self.max_allowed_ms = max_allowed_ms
        self.strict_less_than_cut = strict_less_than_cut
        self.allowed_frames = allowed_frames

        self._tables_accessed: set[str] = set()
        self._columns_accessed: dict[str, set[str]] = defaultdict(set)
        self._active_query_tables: set[str] = set()
        self._active_query_columns: dict[str, set[str]] = defaultdict(set)
        self._active_query_authorizer_calls = 0
        self._frames_queried: set[str] = set()
        self._rows_read_by_table: dict[str, int] = defaultdict(int)
        self._query_log: list[dict[str, Any]] = []
        self._m5_bars_read = 0
        self._forbidden_frame_rows_read = 0
        self._oi_rows_read = 0
        self._post_cut_rows_read = 0
        self._blocked_attempts = 0
        self._max_observed_available_ms: int | None = None
        self._schema_provenance_sha256 = ""
        self._authorizer_installed = False
        self._closed = False

        uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=10,
            isolation_level=None,
            cached_statements=0,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA query_only=ON")
            self._schema_provenance_sha256 = self._verify_physical_schema(conn)
            conn.set_authorizer(self._authorizer)
        except Exception:
            conn.close()
            raise
        self._conn = conn
        self._authorizer_installed = True

    @staticmethod
    def _verify_physical_schema(conn: sqlite3.Connection) -> str:
        """Verify allowlisted data tables are physical tables with non-generated audit columns."""
        cur = conn.cursor()
        try:
            master_rows = cur.execute(
                "SELECT name, type, sql FROM sqlite_master "
                "WHERE lower(name) IN ('klines', 'funding', 'store_metadata') "
                "ORDER BY lower(name)"
            ).fetchall()
            snapshot: dict[str, Any] = {}
            for row in master_rows:
                name_l = str(row["name"]).lower()
                obj_type = str(row["type"]).lower()
                ddl = str(row["sql"] or "")
                if obj_type != "table":
                    raise ResearchError(
                        f"FORBIDDEN_BLIND_SCREEN_SCHEMA_TAMPER: {name_l!r} must be a physical "
                        f"table, found {obj_type!r}"
                    )
                if "virtual table" in ddl.lower():
                    raise ResearchError(
                        f"FORBIDDEN_BLIND_SCREEN_SCHEMA_TAMPER: virtual table {name_l!r} is "
                        "forbidden in outcome-blind mode"
                    )
                xinfo_rows = cur.execute(f'PRAGMA table_xinfo("{name_l}")').fetchall()
                protected_audit_cols = (
                    _REQUIRED_PROJECTION_COLUMNS.get(name_l, frozenset()) | _AUDIT_TIMESTAMP_COLUMNS
                )
                cols_meta: list[list[Any]] = []
                for xrow in xinfo_rows:
                    col_name = str(xrow[1]).lower()
                    col_type = str(xrow[2])
                    hidden_code = int(xrow[6])
                    if col_name in protected_audit_cols and hidden_code != 0:
                        raise ResearchError(
                            f"FORBIDDEN_BLIND_SCREEN_SCHEMA_TAMPER: audit column "
                            f"{name_l}.{col_name} must be a physical stored column "
                            f"(hidden={hidden_code})"
                        )
                    cols_meta.append([col_name, col_type, hidden_code])
                snapshot[name_l] = {"type": obj_type, "columns": cols_meta}
        finally:
            cur.close()
        return sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).hexdigest()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._conn.close()
            self._closed = True

    def _authorizer(
        self,
        action_code: int,
        arg1: str | None,
        arg2: str | None,
        db_name: str | None,
        trigger_name: str | None,
    ) -> int:
        _ = trigger_name
        self._active_query_authorizer_calls += 1
        if action_code == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action_code == sqlite3.SQLITE_FUNCTION:
            if arg2 is not None and arg2.lower() in _ALLOWED_BLIND_FUNCTIONS:
                return sqlite3.SQLITE_OK
            self._blocked_attempts += 1
            return sqlite3.SQLITE_DENY
        if action_code == sqlite3.SQLITE_PRAGMA:
            if arg1 is not None and arg1.lower() in _ALLOWED_READONLY_PRAGMAS and arg2 is None:
                return sqlite3.SQLITE_OK
            self._blocked_attempts += 1
            return sqlite3.SQLITE_DENY
        if action_code == sqlite3.SQLITE_READ:
            if db_name is not None and db_name.lower() not in ("", "main"):
                self._blocked_attempts += 1
                return sqlite3.SQLITE_DENY
            table = (arg1 or "").lower()
            col = (arg2 or "").lower()
            if table in _FORBIDDEN_BLIND_TABLES or table not in _ALLOWED_BLIND_TABLES:
                self._blocked_attempts += 1
                return sqlite3.SQLITE_DENY
            allowed_cols = _ALLOWED_BLIND_COLUMNS.get(table, frozenset())
            if col and col not in allowed_cols:
                self._blocked_attempts += 1
                return sqlite3.SQLITE_DENY
            self._tables_accessed.add(table)
            self._active_query_tables.add(table)
            if col:
                self._columns_accessed[table].add(col)
                self._active_query_columns[table].add(col)
            return sqlite3.SQLITE_OK
        # Deny all writes, DDL, ATTACH, DELETE, UPDATE, INSERT, etc.
        self._blocked_attempts += 1
        return sqlite3.SQLITE_DENY

    def _ts_violates_cut(self, ts_ms: int) -> bool:
        if self.strict_less_than_cut:
            return ts_ms >= self.max_allowed_ms
        return ts_ms > self.max_allowed_ms

    def _param_ts_violates_cut(self, ts_ms: int) -> bool:
        return ts_ms > self.max_allowed_ms

    def execute_blind_query(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        expected_table: str | None = None,
    ) -> list[sqlite3.Row]:
        """Execute a strictly audited read-only query, failing closed on all bypass vectors."""
        if self._closed:
            raise ResearchError("OutcomeBlindSQLiteGuard connection is already closed")
        if isinstance(params, (Mapping, str, bytes, bytearray)):
            self._blocked_attempts += 1
            raise ResearchError(
                "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: params must be a positional sequence"
            )
        bound_params = tuple(params)
        sql_clean = " ".join(sql.split())
        if _SQL_OI_TOKEN_RE.search(sql_clean):
            self._blocked_attempts += 1
            raise ResearchError(
                f"FORBIDDEN_BLIND_SCREEN_OI_READ: SQL attempted OI access: {sql_clean!r}"
            )
        if _SQL_5M_LITERAL_RE.search(sql_clean):
            self._blocked_attempts += 1
            raise ResearchError(
                f"FORBIDDEN_BLIND_SCREEN_5M_BAR_READ: SQL literal requested 5m frame: {sql_clean!r}"
            )

        observed_frame_params: list[str] = []
        for p in bound_params:
            if type(p) is str:
                p_norm = p.strip().lower()
                if p_norm == "5m":
                    self._blocked_attempts += 1
                    raise ResearchError(
                        f"FORBIDDEN_BLIND_SCREEN_5M_BAR_READ: bound param requested 5m frame in "
                        f"{sql_clean!r}"
                    )
                if p_norm in self.allowed_frames:
                    observed_frame_params.append(p_norm)
                if p_norm.isdigit():
                    p_int = int(p_norm)
                    if p_int >= _EPOCH_MS_LOWER_BOUND and self._param_ts_violates_cut(p_int):
                        self._blocked_attempts += 1
                        raise ResearchError(
                            f"FORBIDDEN_BLIND_SCREEN_POST_CUT_READ: bound timestamp {p!r} exceeds "
                            f"max_allowed_ms={self.max_allowed_ms}"
                        )
            elif type(p) is int:
                if p >= _EPOCH_MS_LOWER_BOUND and self._param_ts_violates_cut(p):
                    self._blocked_attempts += 1
                    raise ResearchError(
                        f"FORBIDDEN_BLIND_SCREEN_POST_CUT_READ: bound timestamp {p} exceeds "
                        f"max_allowed_ms={self.max_allowed_ms}"
                    )
            elif isinstance(p, (float, Decimal)):
                if p >= _EPOCH_MS_LOWER_BOUND and self._param_ts_violates_cut(int(p)):
                    self._blocked_attempts += 1
                    raise ResearchError(
                        f"FORBIDDEN_BLIND_SCREEN_POST_CUT_READ: bound timestamp {p} exceeds "
                        f"max_allowed_ms={self.max_allowed_ms}"
                    )

        try:
            parsed = _parse_blind_select_sql(sql)
        except ResearchError:
            self._blocked_attempts += 1
            raise

        if parsed is None:
            # Non-SELECT statement (DML/DDL/PRAGMA/VALUES): run against authorizer and always fail closed.
            self._active_query_authorizer_calls = 0
            self._active_query_tables.clear()
            self._active_query_columns.clear()
            cur = self._conn.cursor()
            try:
                cur.execute(sql, bound_params)
            except sqlite3.DatabaseError as exc:
                self._blocked_attempts += 1
                raise ResearchError(f"FORBIDDEN_BLIND_SCREEN_AUTHORIZER_DENIED: {exc}") from exc
            finally:
                cur.close()
            self._blocked_attempts += 1
            raise ResearchError(
                f"FORBIDDEN_BLIND_SCREEN_AUTHORIZER_DENIED: non-SELECT SQL rejected: {sql_clean!r}"
            )

        if expected_table is not None and expected_table.strip().lower() != parsed.table:
            self._blocked_attempts += 1
            raise ResearchError(
                f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: expected_table={expected_table!r} "
                f"does not match FROM table {parsed.table!r}"
            )

        req_cols = _REQUIRED_PROJECTION_COLUMNS.get(parsed.table)
        if not parsed.is_wildcard and req_cols is not None:
            parsed_col_set = frozenset(parsed.projected_columns)
            if not req_cols <= parsed_col_set:
                missing_cols = sorted(req_cols - parsed_col_set)
                self._blocked_attempts += 1
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: query on {parsed.table!r} omitted "
                    f"required audit projection columns {missing_cols}"
                )

        self._active_query_authorizer_calls = 0
        self._active_query_tables.clear()
        self._active_query_columns.clear()
        cur = self._conn.cursor()
        try:
            try:
                cur.execute(sql, bound_params)
            except sqlite3.DatabaseError as exc:
                self._blocked_attempts += 1
                raise ResearchError(f"FORBIDDEN_BLIND_SCREEN_AUTHORIZER_DENIED: {exc}") from exc

            # Fail-closed statement-cache non-bypass & projection provenance checks BEFORE fetchall.
            if self._active_query_authorizer_calls <= 0:
                self._blocked_attempts += 1
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_STATEMENT_CACHE_BYPASS: SQLite authorizer did not "
                    "execute for query"
                )
            if self._active_query_tables != {parsed.table}:
                self._blocked_attempts += 1
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: authorizer observed tables "
                    f"{sorted(self._active_query_tables)} != expected {[parsed.table]}"
                )

            raw_col_names = [str(desc[0]).lower() for desc in (cur.description or ())]
            if not raw_col_names or len(raw_col_names) != len(set(raw_col_names)):
                self._blocked_attempts += 1
                raise ResearchError(
                    "FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: empty or duplicate column names in "
                    "result projection"
                )
            if not parsed.is_wildcard and tuple(raw_col_names) != parsed.projected_columns:
                self._blocked_attempts += 1
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: result columns {raw_col_names} do "
                    f"not match parsed projection {list(parsed.projected_columns)}"
                )

            col_names = frozenset(raw_col_names)
            allowed_cols = _ALLOWED_BLIND_COLUMNS.get(parsed.table, frozenset())
            auth_cols = self._active_query_columns.get(parsed.table, set())
            if not col_names <= allowed_cols or not col_names <= auth_cols:
                self._blocked_attempts += 1
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: projected columns "
                    f"{sorted(col_names)} could not be proven against physical authorizer reads "
                    f"{sorted(auth_cols)} on {parsed.table!r}"
                )

            if req_cols is not None and not (req_cols <= col_names and req_cols <= auth_cols):
                missing_cols = sorted(req_cols - (col_names & auth_cols))
                self._blocked_attempts += 1
                raise ResearchError(
                    f"FORBIDDEN_BLIND_SCREEN_PROJECTION_BYPASS: query on {parsed.table!r} omitted "
                    f"required audit projection columns {missing_cols}"
                )

            rows = cur.fetchall()
        finally:
            cur.close()

        first_violation: str | None = None
        row_max_ts: int | None = None
        observed_row_frames: set[str] = set()
        for row in rows:
            if parsed.table == "klines" or "frame" in col_names:
                raw_frame = row["frame"]
                if type(raw_frame) is not str:
                    self._forbidden_frame_rows_read += 1
                    if first_violation is None:
                        first_violation = (
                            f"FORBIDDEN_BLIND_SCREEN_5M_BAR_READ: query returned non-string frame "
                            f"{raw_frame!r}"
                        )
                else:
                    frame_val = raw_frame.lower()
                    if frame_val == "5m" or frame_val not in self.allowed_frames:
                        if frame_val == "5m":
                            self._m5_bars_read += 1
                        else:
                            self._forbidden_frame_rows_read += 1
                        if first_violation is None:
                            first_violation = (
                                f"FORBIDDEN_BLIND_SCREEN_5M_BAR_READ: query returned forbidden "
                                f"frame {frame_val!r}"
                            )
                    else:
                        observed_row_frames.add(frame_val)
            for ts_col in ("available_ms", "close_ms", "funding_time_ms"):
                if ts_col in col_names:
                    raw_ts = row[ts_col]
                    if type(raw_ts) is not int:
                        self._post_cut_rows_read += 1
                        if first_violation is None:
                            first_violation = (
                                f"FORBIDDEN_BLIND_SCREEN_POST_CUT_READ: returned non-integer "
                                f"{ts_col}={raw_ts!r}"
                            )
                        continue
                    if self._ts_violates_cut(raw_ts):
                        self._post_cut_rows_read += 1
                        if first_violation is None:
                            first_violation = (
                                f"FORBIDDEN_BLIND_SCREEN_POST_CUT_READ: returned {ts_col}={raw_ts} "
                                f"violates cut max_allowed_ms={self.max_allowed_ms} "
                                f"(strict_less={self.strict_less_than_cut})"
                            )
                    elif row_max_ts is None or raw_ts > row_max_ts:
                        row_max_ts = raw_ts

        if first_violation is not None:
            self._blocked_attempts += 1
            raise ResearchError(first_violation)

        if row_max_ts is not None and (
            self._max_observed_available_ms is None or row_max_ts > self._max_observed_available_ms
        ):
            self._max_observed_available_ms = row_max_ts
        self._frames_queried.update(observed_row_frames)
        for f_param in observed_frame_params:
            self._frames_queried.add(f_param)
        self._rows_read_by_table[parsed.table] += len(rows)
        self._query_log.append(
            {
                "table": parsed.table,
                "sql": sql_clean,
                "params": [str(p) for p in bound_params],
                "rows_returned": len(rows),
                "max_row_ts_ms": row_max_ts,
                "authorizer_invocations": self._active_query_authorizer_calls,
                "structural_sha256": parsed.structural_sha256,
            }
        )
        return rows

    def provenance_report(self) -> dict[str, Any]:
        """Return machine-verifiable live query provenance telemetry."""
        outcome_prices_read = (
            self._m5_bars_read + self._forbidden_frame_rows_read + self._post_cut_rows_read
        )
        return {
            "authorizer_installed": self._authorizer_installed,
            "self_owned_readonly_connection": True,
            "cached_statements": 0,
            "schema_provenance_sha256": self._schema_provenance_sha256,
            "sqlite_path": self.sqlite_path,
            "queries_executed": len(self._query_log),
            "tables_accessed": sorted(self._tables_accessed),
            "columns_accessed": {
                tbl: sorted(cols) for tbl, cols in sorted(self._columns_accessed.items())
            },
            "frames_queried": sorted(self._frames_queried),
            "rows_read_by_table": dict(sorted(self._rows_read_by_table.items())),
            "m5_bars_read": self._m5_bars_read,
            "forbidden_frame_rows_read": self._forbidden_frame_rows_read,
            "oi_rows_read": self._oi_rows_read,
            "post_cut_rows_read": self._post_cut_rows_read,
            "outcome_prices_read": outcome_prices_read,
            "max_observed_available_ms": self._max_observed_available_ms,
            "max_allowed_ms": self.max_allowed_ms,
            "strict_less_than_cut": self.strict_less_than_cut,
            "blocked_attempts": self._blocked_attempts,
            "query_log": list(self._query_log),
        }


def vol_comp_contiguous_plan(*, max_hold_hours: int = VC_MAX_HOLD_HOURS) -> SwingMacroContiguousPlan:
    """Return canonical ``SWING_MACRO_CONTIGUOUS`` plan with ``max_hold_hours`` outer-wall purge."""
    if type(max_hold_hours) is not int or max_hold_hours <= 0:
        raise ResearchError("max_hold_hours must be a positive integer")
    return swing_macro_contiguous_plan(max_hold_ms=max_hold_hours * HOUR)


# ---------------------------------------------------------------------------
# Causal Evaluator for S02-V2-ATR-FLOOR (Strictly Pre-Cut, 0 Outcome Tuning)
# ---------------------------------------------------------------------------


@exact
def evaluate_s02_v2_atr_floor_signal(
    market: MarketSlice,
    *,
    floor_spec: S02V2CausalStopFloorSpec | None = None,
) -> CandidateSignalEvaluation:
    """Evaluate ``S02-V2-ATR-FLOOR`` causally using ``max(d_stop_struct, 2.0 * ATR_14(4h))``.

    Delegates core setup logic to ``evaluate_s02_v2_signal`` without mutating ``S02-V2``;
    computes ``ATR_14(4h)`` strictly from finalized causal 4h bars ``<= decision_ms``.
    """
    spec = floor_spec or S02V2CausalStopFloorSpec()
    raw_cfg = S02V2AuditConfig(
        max_hold_hours=spec.max_hold_hours,
        stop_corridor_min_bps=spec.stop_corridor_min_bps,
        stop_corridor_max_bps=spec.stop_corridor_max_bps,
        enforce_stop_corridor=False,
    )
    base_ev = evaluate_s02_v2_signal(market, config=raw_cfg)
    if (
        not base_ev.passed_core_rules_before_corridor
        or base_ev.direction is None
        or base_ev.close_price is None
        or base_ev.d_stop_price is None
    ):
        return CandidateSignalEvaluation(
            strategy_id=spec.strategy_id,
            symbol=base_ev.symbol,
            decision_ms=base_ev.decision_ms,
            eligible=False,
            direction=base_ev.direction,
            reasons=base_ev.reasons,
            router_v3_state=base_ev.router_v3_state,
            close_price=base_ev.close_price,
            d_stop_price=base_ev.d_stop_price,
            d_stop_bps=base_ev.d_stop_bps,
            passed_core_rules_before_corridor=False,
            passed_stop_corridor=False,
        )

    bars_4h = market.bars.get("4h", ())
    _check_causal_visibility(bars_4h, market.decision_ms)
    if len(bars_4h) < spec.atr_period_4h + 2:
        return CandidateSignalEvaluation(
            strategy_id=spec.strategy_id,
            symbol=base_ev.symbol,
            decision_ms=base_ev.decision_ms,
            eligible=False,
            direction=base_ev.direction,
            reasons=("INSUFFICIENT_4H_ATR_WARMUP",),
            router_v3_state=base_ev.router_v3_state,
            close_price=base_ev.close_price,
            passed_core_rules_before_corridor=False,
            passed_stop_corridor=False,
        )
    atr_seq = atr_series(bars_4h[-WARMUP_V3:], spec.atr_period_4h)
    atr_curr = atr_seq[-1]
    if atr_curr <= ZERO:
        return CandidateSignalEvaluation(
            strategy_id=spec.strategy_id,
            symbol=base_ev.symbol,
            decision_ms=base_ev.decision_ms,
            eligible=False,
            direction=base_ev.direction,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state=base_ev.router_v3_state,
            close_price=base_ev.close_price,
            passed_core_rules_before_corridor=False,
            passed_stop_corridor=False,
        )

    floored_stop_price = max(base_ev.d_stop_price, spec.atr_floor_mult * atr_curr)
    floored_stop_bps = (floored_stop_price / base_ev.close_price) * BPS
    passed_corridor = spec.stop_corridor_min_bps <= floored_stop_bps <= spec.stop_corridor_max_bps
    reasons: list[str] = []
    if not passed_corridor:
        if floored_stop_bps < spec.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    return CandidateSignalEvaluation(
        strategy_id=spec.strategy_id,
        symbol=base_ev.symbol,
        decision_ms=base_ev.decision_ms,
        eligible=len(reasons) == 0,
        direction=base_ev.direction,
        reasons=tuple(reasons),
        router_v3_state=base_ev.router_v3_state,
        close_price=base_ev.close_price,
        d_stop_price=floored_stop_price,
        d_stop_bps=floored_stop_bps,
        passed_core_rules_before_corridor=True,
        passed_stop_corridor=passed_corridor,
    )


# ---------------------------------------------------------------------------
# Candidate A: VOL_COMP_FLOW_RELEASE_V1 Simulator Config, Spec & Matched Control
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VolCompFlowReleaseSimConfig:
    """Complete immutable entry, corridor, matched-control, and Chandelier exit config."""

    bb_period_4h: int = VC_BB_PERIOD_4H
    atr_period_4h: int = VC_ATR_PERIOD_4H
    comp_lookback_4h: int = VC_COMP_LOOKBACK_4H
    comp_quantile: Decimal = VC_COMP_QUANTILE
    donchian_lookback_4h: int = VC_DONCHIAN_LOOKBACK_4H
    tr_expansion_mult: Decimal = VC_TR_EXPANSION_MULT
    tbi_4h_threshold: Decimal = VC_TBI_4H_THRESHOLD
    stop_atr_mult: Decimal = VC_STOP_ATR_MULT
    stop_corridor_min_bps: Decimal = STOP_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = STOP_CORRIDOR_MAX_BPS
    max_hold_hours: int = VC_MAX_HOLD_HOURS

    # Matched comparator switch (False omits compression coil & TBI_4h impulse ONLY)
    enable_coil_and_flow_filter: bool = True

    # Execution & Chandelier exit parameters
    entry_delay_bars: int = VC_DEFAULT_ENTRY_DELAY_BARS
    trail_activate_mfe_r: Decimal = VC_DEFAULT_TRAIL_ACTIVATE_MFE_R
    trail_atr_mult: Decimal = VC_DEFAULT_TRAIL_ATR_MULT
    hard_target_r_mult: Decimal | None = None
    intrabar_policy: str = CONSERVATIVE_STOP_FIRST

    def __post_init__(self) -> None:
        _ = self.to_signal_config()
        if type(self.enable_coil_and_flow_filter) is not bool:
            raise ResearchError("enable_coil_and_flow_filter must be a bool")
        if type(self.entry_delay_bars) is not int or self.entry_delay_bars not in {0, 1, 2}:
            raise ResearchError("entry_delay_bars must be 0, 1, or 2 (5m bars)")
        object.__setattr__(self, "trail_activate_mfe_r", decimal(self.trail_activate_mfe_r))
        object.__setattr__(self, "trail_atr_mult", decimal(self.trail_atr_mult))
        if self.trail_activate_mfe_r <= ZERO or self.trail_atr_mult <= ZERO:
            raise ResearchError("trail_activate_mfe_r and trail_atr_mult must be positive")
        if self.hard_target_r_mult is not None:
            ht = decimal(self.hard_target_r_mult)
            if ht <= ZERO:
                raise ResearchError("hard_target_r_mult must be positive when set")
            object.__setattr__(self, "hard_target_r_mult", ht)
        if self.intrabar_policy != CONSERVATIVE_STOP_FIRST:
            raise ResearchError("Only CONSERVATIVE_STOP_FIRST intrabar precedence is supported")

    def to_signal_config(self) -> VolCompFlowReleaseConfig:
        """Project entry/corridor/hold fields into the frozen L1 ``VolCompFlowReleaseConfig``."""
        return VolCompFlowReleaseConfig(
            bb_period_4h=self.bb_period_4h,
            atr_period_4h=self.atr_period_4h,
            comp_lookback_4h=self.comp_lookback_4h,
            comp_quantile=self.comp_quantile,
            donchian_lookback_4h=self.donchian_lookback_4h,
            tr_expansion_mult=self.tr_expansion_mult,
            tbi_4h_threshold=self.tbi_4h_threshold,
            stop_atr_mult=self.stop_atr_mult,
            stop_corridor_min_bps=self.stop_corridor_min_bps,
            stop_corridor_max_bps=self.stop_corridor_max_bps,
            max_hold_hours=self.max_hold_hours,
        )

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def required_4h_bars(self) -> int:
        return self.to_signal_config().required_4h_bars

    @property
    def strategy_id(self) -> str:
        return (
            VOL_COMP_STRATEGY_ID
            if self.enable_coil_and_flow_filter
            else VOL_COMP_CONTROL_ID
        )

    @property
    def signal_spec_hash(self) -> str:
        return build_vol_comp_signal_spec(self).spec_hash


def build_vol_comp_signal_spec(config: VolCompFlowReleaseSimConfig | None = None) -> StrategySpec:
    """Build canonical entry-signal ``StrategySpec`` for treatment or matched control."""
    cfg = config or VolCompFlowReleaseSimConfig()
    if cfg.enable_coil_and_flow_filter:
        return build_vol_comp_flow_release_spec(cfg.to_signal_config())
    return StrategySpec(
        strategy_id=VOL_COMP_CONTROL_ID,
        version=VOL_COMP_SIM_VERSION,
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=("DONCHIAN_20_CHANNEL_RELEASE_4H_V1",),
        entry="VOL_COMP_BREAKOUT_NO_COIL_FLOW_4H_V1",
        exit=VOL_COMP_EXIT_MODE,
        parameters={
            "atr_period_4h": cfg.atr_period_4h,
            "donchian_lookback_4h": cfg.donchian_lookback_4h,
            "tr_expansion_mult": cfg.tr_expansion_mult,
            "stop_atr_mult": cfg.stop_atr_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_coil_and_flow_filter": False,
        },
        warmup_bars={"1d": WARMUP_V3, "4h": cfg.required_4h_bars},
    )


def build_vol_comp_sim_spec(config: VolCompFlowReleaseSimConfig | None = None) -> StrategySpec:
    """Build complete immutable ``StrategySpec`` covering entry, corridor, and exit params."""
    cfg = config or VolCompFlowReleaseSimConfig()
    factors = (
        (
            "ADAPTIVE_VOL_COMPRESSION_COIL_4H_V1",
            "DONCHIAN_20_CHANNEL_RELEASE_4H_V1",
            "TBI_4H_IMPULSE_FLOW_V1",
        )
        if cfg.enable_coil_and_flow_filter
        else ("DONCHIAN_20_CHANNEL_RELEASE_4H_V1",)
    )
    return StrategySpec(
        strategy_id=cfg.strategy_id,
        version=VOL_COMP_SIM_VERSION,
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=factors,
        entry=(
            "VOL_COMP_FLOW_RELEASE_4H_V1"
            if cfg.enable_coil_and_flow_filter
            else "VOL_COMP_BREAKOUT_NO_COIL_FLOW_4H_V1"
        ),
        exit=VOL_COMP_EXIT_MODE,
        parameters={
            "bb_period_4h": cfg.bb_period_4h,
            "atr_period_4h": cfg.atr_period_4h,
            "comp_lookback_4h": cfg.comp_lookback_4h,
            "comp_quantile": cfg.comp_quantile,
            "donchian_lookback_4h": cfg.donchian_lookback_4h,
            "tr_expansion_mult": cfg.tr_expansion_mult,
            "tbi_4h_threshold": cfg.tbi_4h_threshold,
            "stop_atr_mult": cfg.stop_atr_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_coil_and_flow_filter": cfg.enable_coil_and_flow_filter,
            "entry_delay_bars": cfg.entry_delay_bars,
            "trail_activate_mfe_r": cfg.trail_activate_mfe_r,
            "trail_atr_mult": cfg.trail_atr_mult,
            "hard_target_r_mult": cfg.hard_target_r_mult,
            "intrabar_policy": cfg.intrabar_policy,
            "funding_exit_priority": CROWDING_FUNDING_EXIT_PRIORITY_V2,
            "signal_spec_hash": cfg.signal_spec_hash,
        },
        warmup_bars={"1d": WARMUP_V3, "4h": cfg.required_4h_bars},
    )


def build_vol_comp_matched_control_config(
    treatment_config: VolCompFlowReleaseSimConfig | None = None,
) -> VolCompFlowReleaseSimConfig:
    """Return fixed matched breakout comparator omitting coil & TBI flow filters ONLY."""
    cfg = treatment_config or VolCompFlowReleaseSimConfig()
    return VolCompFlowReleaseSimConfig(
        bb_period_4h=cfg.bb_period_4h,
        atr_period_4h=cfg.atr_period_4h,
        comp_lookback_4h=cfg.comp_lookback_4h,
        comp_quantile=cfg.comp_quantile,
        donchian_lookback_4h=cfg.donchian_lookback_4h,
        tr_expansion_mult=cfg.tr_expansion_mult,
        tbi_4h_threshold=cfg.tbi_4h_threshold,
        stop_atr_mult=cfg.stop_atr_mult,
        stop_corridor_min_bps=cfg.stop_corridor_min_bps,
        stop_corridor_max_bps=cfg.stop_corridor_max_bps,
        max_hold_hours=cfg.max_hold_hours,
        enable_coil_and_flow_filter=False,
        entry_delay_bars=cfg.entry_delay_bars,
        trail_activate_mfe_r=cfg.trail_activate_mfe_r,
        trail_atr_mult=cfg.trail_atr_mult,
        hard_target_r_mult=cfg.hard_target_r_mult,
        intrabar_policy=cfg.intrabar_policy,
    )


# ---------------------------------------------------------------------------
# Causal Entry Signal Evaluator (Treatment + Matched Control)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VolCompSignalEvaluation:
    """Deterministic causal signal evaluation record for treatment and matched control."""

    strategy_id: str
    symbol: str
    decision_ms: int
    eligible: bool
    direction: str | None
    reasons: tuple[str, ...]
    router_v3_state: str
    close_price: Decimal | None = None
    atr_14_4h: Decimal | None = None
    tbi_4h: Decimal | None = None
    d_stop_price: Decimal | None = None
    d_stop_bps: Decimal | None = None
    passed_core_rules_before_corridor: bool = False
    passed_stop_corridor: bool = False
    passed_coil_and_flow_filter: bool | None = None


@exact
def evaluate_vol_comp_entry_signal(
    market: MarketSlice,
    *,
    config: VolCompFlowReleaseSimConfig | None = None,
) -> VolCompSignalEvaluation:
    """Evaluate treatment (locked L1 reuse) or matched breakout-only control causally."""
    cfg = config or VolCompFlowReleaseSimConfig()

    if cfg.enable_coil_and_flow_filter:
        ev = evaluate_vol_comp_flow_release_signal(market, config=cfg.to_signal_config())
        bars_4h = market.bars.get("4h", ())
        atr_curr: Decimal | None = None
        tbi_val: Decimal | None = None
        if len(bars_4h) >= cfg.required_4h_bars:
            h4 = bars_4h[-cfg.required_4h_bars :]
            atr_curr = atr_series(h4, cfg.atr_period_4h)[-1]
            try:
                tbi_val = compute_tbi_4h(h4[-1])
            except ResearchError:
                tbi_val = None
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=ev.symbol,
            decision_ms=ev.decision_ms,
            eligible=ev.eligible,
            direction=ev.direction,
            reasons=ev.reasons,
            router_v3_state=ev.router_v3_state,
            close_price=ev.close_price,
            atr_14_4h=atr_curr,
            tbi_4h=tbi_val,
            d_stop_price=ev.d_stop_price,
            d_stop_bps=ev.d_stop_bps,
            passed_core_rules_before_corridor=ev.passed_core_rules_before_corridor,
            passed_stop_corridor=ev.passed_stop_corridor,
            passed_coil_and_flow_filter=ev.passed_core_rules_before_corridor,
        )

    # Matched control: identical Donchian breakout + TR expansion + Router V3 non-F + corridor,
    # omitting ONLY the prior volatility-compression coil and TBI_4h impulse filters.
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_4H != 0:
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("UNALIGNED_4H_DECISION_MS",),
            router_v3_state="NOT_EVALUATED",
        )
    bars_4h = market.bars.get("4h", ())
    bars_1d = market.bars.get("1d", ())
    _check_causal_visibility(bars_4h, decision_ms)
    _check_causal_visibility(bars_1d, decision_ms)

    req_4h = cfg.required_4h_bars
    if len(bars_4h) < req_4h or len(bars_1d) < WARMUP_V3:
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )
    h4 = bars_4h[-req_4h:]
    if not _is_contiguous_tail(h4[-WARMUP_V3:], decision_ms, WIDTH_4H):
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_CONTIGUOUS_4H_TAIL",),
            router_v3_state=RegimeStateV3.UNKNOWN.value,
        )

    curr = h4[-1]
    prev = h4[-2]
    prior_box = h4[-(cfg.donchian_lookback_4h + 1) : -1]
    box_high = max(b.high for b in prior_box)
    box_low = min(b.low for b in prior_box)
    if curr.close > box_high:
        direction = "LONG"
    elif curr.close < box_low:
        direction = "SHORT"
    else:
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_CHANNEL_BREAKOUT",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    atr_seq = atr_series(h4, cfg.atr_period_4h)
    atr_curr = atr_seq[-1]
    atr_prev = atr_seq[-2]
    if atr_curr <= ZERO or atr_prev <= ZERO:
        return VolCompSignalEvaluation(
            strategy_id=VOL_COMP_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    reasons: list[str] = []
    tr_curr = compute_true_range(prev, curr)
    if tr_curr < cfg.tr_expansion_mult * atr_prev:
        reasons.append("RANGE_EXPANSION_NOT_MET")

    v3_snap = evaluate_router_v3_state(market.symbol, decision_ms, bars_1d, h4[-WARMUP_V3:])
    if v3_snap.state == RegimeStateV3.SHOCK_DISLOCATION:
        reasons.append("ROUTER_V3_STATE_F_SHOCK_DISLOCATION")
    elif v3_snap.state in {RegimeStateV3.INSUFFICIENT_WARMUP, RegimeStateV3.UNKNOWN}:
        reasons.append(f"ROUTER_V3_{v3_snap.state.value}")

    passed_core = len(reasons) == 0

    d_stop_price = cfg.stop_atr_mult * atr_curr
    d_stop_bps = (d_stop_price / curr.close) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= d_stop_bps <= cfg.stop_corridor_max_bps
    if not passed_corridor:
        if d_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    # Compute telemetry indicating whether the omitted coil + TBI_4h filter would also have passed
    tbi_val: Decimal | None = None
    passed_cf: bool | None = None
    try:
        tbi_val = compute_tbi_4h(curr)
    except ResearchError:
        tbi_val = None
    if tbi_val is not None:
        from .metrics import percentile as _pct

        prior_closes = tuple(b.close for b in h4[:-1])
        bbw_seq = compute_bb_width_series(prior_closes, cfg.bb_period_4h)
        bbw_win = bbw_seq[-cfg.comp_lookback_4h :]
        bbw_ok = bbw_win[-1] <= _pct(sorted(bbw_win), cfg.comp_quantile)
        atr_prior_tail = atr_seq[-(cfg.comp_lookback_4h + 1) : -1]
        close_prior_tail = prior_closes[-cfg.comp_lookback_4h :]
        atr_pct_win = [
            a / c for a, c in zip(atr_prior_tail, close_prior_tail, strict=True) if c > ZERO
        ]
        atr_ok = atr_pct_win[-1] <= _pct(sorted(atr_pct_win), cfg.comp_quantile)
        flow_ok = (
            tbi_val >= cfg.tbi_4h_threshold
            if direction == "LONG"
            else tbi_val <= -cfg.tbi_4h_threshold
        )
        passed_cf = (bbw_ok or atr_ok) and flow_ok

    return VolCompSignalEvaluation(
        strategy_id=VOL_COMP_CONTROL_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=curr.close,
        atr_14_4h=atr_curr,
        tbi_4h=tbi_val,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=passed_core,
        passed_stop_corridor=passed_corridor,
        passed_coil_and_flow_filter=passed_cf,
    )


# ---------------------------------------------------------------------------
# Causal Single-Symbol Simulator (Unthrottled 1.0R, SIMPLE_CHANDELIER_7D_V1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SimulatedVolCompTrade:
    """Completed unthrottled ``1.0R`` trade record compatible with ``build_daily_mtm_series``."""

    strategy_id: str
    symbol: str
    direction: str
    exit_mode: str
    decision_ms: int
    entry_ms: int
    exit_ms: int
    entry_price: Decimal
    initial_stop_price: Decimal
    final_stop_price: Decimal
    target_price: Decimal | None
    risk_per_base: Decimal
    initial_quantity: Decimal
    fills: tuple[Fill, ...]
    funding: tuple[FundingCashflow, ...]
    exit_reason: str
    trail_activated: bool
    ambiguous_intrabar_hit: bool
    watermark: Decimal
    mfe_r: Decimal
    mae_r: Decimal
    gross_pnl: Decimal
    fees: Decimal
    slippage: Decimal
    funding_pnl: Decimal
    net_pnl: Decimal
    gross_r: Decimal
    net_r: Decimal
    d_stop_bps_at_signal: Decimal
    passed_coil_and_flow_filter: bool | None


@dataclass(frozen=True, slots=True)
class VolCompSimulationResult:
    """Single-symbol deterministic replay output compatible with ``build_daily_mtm_series``."""

    strategy_id: str
    spec_hash: str
    signal_spec_hash: str
    symbol: str
    exit_mode: str
    trades: tuple[SimulatedVolCompTrade, ...]
    signals_evaluated: int
    signals_eligible: int
    suppressed_while_open: int
    ambiguous_intrabar_count: int
    window_end_exits: int
    boundary_violations: int
    funding_events_charged: int
    funding_proxy_events: int
    unit_risk_usdt: Decimal


class VolCompFlowReleaseSimulator:
    """Causal single-symbol simulator for ``VOL_COMP_FLOW_RELEASE_V1`` & its matched control.

    Bar precedence (aligned 1:1 with ``FLOW`` V2 & Trial #31 ``CrowdingExhaustionSimulator``):
    1. ``NEXT_OPEN_GAP_STOP`` (immediate gap through active stop at 5m open)
    2. ``DEFERRED_OPEN_AND_INTERIOR_FUNDING`` (``through_ms = bar.close_ms - 1``)
    3. ``INTRABAR_STOP_FIRST`` (``CONSERVATIVE_STOP_FIRST`` vs optional hard target)
    4. ``INTRABAR_HARD_TARGET`` (if ``hard_target_r_mult`` is configured)
    5. ``CLOSED_4H_CHANDELIER_UPDATE`` (activates at ``MFE >= trail_activate_mfe_r``,
       ratchets stop monotonically favorably using finalized 4H ``ATR_14(4h)``, effective
       strictly from the NEXT 5m bar open)
    6. ``TIME_EXIT_7D`` / ``WINDOW_END`` (posts exact-close funding ``through_ms = bar.close_ms``
       before liquidation at 5m close).
    """

    def __init__(
        self,
        *,
        config: VolCompFlowReleaseSimConfig | None = None,
        cost: CostModel = TRIAL32_BASE_COSTS,
        instrument: InstrumentModel | None = None,
        unit_risk_usdt: Decimal = _DEFAULT_UNIT_RISK_USDT,
        funding_multiplier: Decimal = _DEFAULT_FUNDING_MULT,
        adverse_funding_only: bool = False,
    ) -> None:
        self.config = config or VolCompFlowReleaseSimConfig()
        self.spec = build_vol_comp_sim_spec(self.config)
        self.cost = cost
        self.instrument_override = instrument
        self.unit_risk_usdt = decimal(unit_risk_usdt)
        self.funding_multiplier = decimal(funding_multiplier)
        self.adverse_funding_only = adverse_funding_only
        if self.unit_risk_usdt <= ZERO:
            raise ResearchError("unit_risk_usdt must be positive")
        if self.funding_multiplier < ZERO:
            raise ResearchError("funding_multiplier must be nonnegative")

    @exact
    def run(
        self,
        tape: MarketTape,
        *,
        entry_window: Window,
        outer_window: Window,
    ) -> VolCompSimulationResult:
        """Simulate deterministically on a ``MarketTape`` inside ``entry_window``/``outer_window``."""
        if entry_window.start_ms < outer_window.start_ms or entry_window.end_ms > outer_window.end_ms:
            raise ResearchError("entry_window must lie inside outer_window")
        if entry_window.end_ms + self.config.max_hold_ms > outer_window.end_ms:
            raise ResearchError(
                "entry_window.end_ms + max_hold_ms exceeds outer_window.end_ms (purge violation)"
            )

        instrument = self.instrument_override or instrument_for_symbol(tape.symbol)
        bars_5m = tape.bars.get("5m", ())
        bars_4h = tape.bars.get("4h", ())
        bars_1d = tape.bars.get("1d", ())
        if not bars_5m or not bars_4h:
            raise SimulationDataGap("Missing 5m or 4h bars on tape")

        m5_by_open: dict[int, Kline] = {bar.open_ms: bar for bar in bars_5m}
        m5_by_close: dict[int, Kline] = {bar.close_ms: bar for bar in bars_5m}
        h4_by_close: dict[int, int] = {bar.close_ms: idx for idx, bar in enumerate(bars_4h)}
        d1_closes = [bar.close_ms for bar in bars_1d]
        funding_rows = tuple(tape.funding)

        trades: list[SimulatedVolCompTrade] = []
        signals_evaluated = 0
        signals_eligible = 0
        suppressed_while_open = 0
        ambiguous_intrabar_count = 0
        window_end_exits = 0
        boundary_violations = 0
        funding_events_charged = 0
        funding_proxy_events = 0
        busy_until_ms = 0

        req_4h = self.config.required_4h_bars

        for h4_idx, h4_bar in enumerate(bars_4h):
            decision_ms = h4_bar.close_ms
            if decision_ms < entry_window.start_ms:
                continue
            if decision_ms >= entry_window.end_ms:
                break

            d1_end = bisect_right(d1_closes, decision_ms)
            slice_bars = {
                "4h": bars_4h[max(0, h4_idx + 1 - req_4h) : h4_idx + 1],
                "1d": bars_1d[max(0, d1_end - WARMUP_V3) : d1_end],
            }
            market = MarketSlice(tape.symbol, decision_ms, slice_bars)
            signals_evaluated += 1
            ev = evaluate_vol_comp_entry_signal(market, config=self.config)
            if (
                not ev.eligible
                or ev.direction is None
                or ev.d_stop_price is None
                or ev.d_stop_bps is None
            ):
                continue
            signals_eligible += 1

            if decision_ms < busy_until_ms:
                suppressed_while_open += 1
                continue

            entry_bar_open_ms = decision_ms + self.config.entry_delay_bars * WIDTH_5M
            entry_bar = m5_by_open.get(entry_bar_open_ms)
            if entry_bar is None:
                raise SimulationDataGap(
                    f"Missing +{self.config.entry_delay_bars * 5}m entry bar at {entry_bar_open_ms} "
                    f"for {tape.symbol}"
                )
            if entry_bar_open_ms + self.config.max_hold_ms > outer_window.end_ms:
                boundary_violations += 1
                continue

            prior_m5 = m5_by_close.get(entry_bar_open_ms)
            trade = self._simulate_single_trade(
                symbol=tape.symbol,
                decision_ms=decision_ms,
                entry_bar=entry_bar,
                prior_5m_close=prior_m5.close if prior_m5 is not None else None,
                direction=ev.direction,
                d_stop_price=ev.d_stop_price,
                d_stop_bps_at_signal=ev.d_stop_bps,
                passed_coil_and_flow_filter=ev.passed_coil_and_flow_filter,
                instrument=instrument,
                m5_by_open=m5_by_open,
                bars_4h=bars_4h,
                h4_by_close=h4_by_close,
                funding_rows=funding_rows,
                outer_end_ms=outer_window.end_ms,
            )
            if trade.ambiguous_intrabar_hit:
                ambiguous_intrabar_count += 1
            if trade.exit_reason == "WINDOW_END":
                window_end_exits += 1
            funding_events_charged += len(trade.funding)
            funding_proxy_events += sum(
                1 for fc in trade.funding if fc.mark_basis != "ARCHIVED_MARK"
            )
            trades.append(trade)
            busy_until_ms = trade.exit_ms

        return VolCompSimulationResult(
            strategy_id=self.config.strategy_id,
            spec_hash=self.spec.spec_hash,
            signal_spec_hash=self.config.signal_spec_hash,
            symbol=tape.symbol,
            exit_mode=VOL_COMP_EXIT_MODE,
            trades=tuple(trades),
            signals_evaluated=signals_evaluated,
            signals_eligible=signals_eligible,
            suppressed_while_open=suppressed_while_open,
            ambiguous_intrabar_count=ambiguous_intrabar_count,
            window_end_exits=window_end_exits,
            boundary_violations=boundary_violations,
            funding_events_charged=funding_events_charged,
            funding_proxy_events=funding_proxy_events,
            unit_risk_usdt=self.unit_risk_usdt,
        )

    @exact
    def _simulate_single_trade(
        self,
        *,
        symbol: str,
        decision_ms: int,
        entry_bar: Kline,
        prior_5m_close: Decimal | None,
        direction: str,
        d_stop_price: Decimal,
        d_stop_bps_at_signal: Decimal,
        passed_coil_and_flow_filter: bool | None,
        instrument: InstrumentModel,
        m5_by_open: Mapping[int, Kline],
        bars_4h: Sequence[Kline],
        h4_by_close: Mapping[int, int],
        funding_rows: Sequence[Funding],
        outer_end_ms: int,
    ) -> SimulatedVolCompTrade:
        sign = 1 if direction == "LONG" else -1
        entry_ms = entry_bar.open_ms
        max_exit_ms = min(entry_ms + self.config.max_hold_ms, outer_end_ms)

        # Conservative initial stop rounded away from entry
        raw_stop = entry_bar.open - sign * d_stop_price
        initial_stop = round_grid(raw_stop, instrument.tick, up=(sign < 0))
        raw_risk = sign * (entry_bar.open - initial_stop)
        if initial_stop <= ZERO or raw_risk <= ZERO:
            raise ResearchError("Invalid initial stop geometry in VolCompFlowReleaseSimulator")
        qty_init = max(
            round_grid(self.unit_risk_usdt / raw_risk, instrument.lot_step, up=False),
            instrument.minimum_quantity,
        )
        entry_fill = fill(
            self.cost,
            time_ms=entry_ms,
            sign=sign,
            quantity=qty_init,
            reference_price=entry_bar.open,
            reason="ENTRY_NEXT_OPEN_5M",
            entry=True,
        )
        # Re-anchor stop & target strictly relative to actual modeled entry_fill.price
        raw_stop_anchored = entry_fill.price - sign * d_stop_price
        stop_price = round_grid(raw_stop_anchored, instrument.tick, up=(sign < 0))
        risk_per_base = sign * (entry_fill.price - stop_price)
        if stop_price <= ZERO or risk_per_base <= ZERO:
            raise ResearchError("Invalid anchored stop geometry in VolCompFlowReleaseSimulator")
        initial_stop_price = stop_price

        target_price: Decimal | None = None
        if self.config.hard_target_r_mult is not None:
            raw_tgt = entry_fill.price + sign * self.config.hard_target_r_mult * risk_per_base
            target_price = round_grid(raw_tgt, instrument.tick, up=(sign < 0))

        fills: list[Fill] = [entry_fill]
        fundings: list[FundingCashflow] = []
        cursor = ChronologicalFundingCursor(funding_rows, start_ts=entry_ms)

        watermark = entry_fill.price
        worst_price = entry_fill.price
        trail_active = False
        ambiguous_hit = False
        exit_reason = "TIME_EXIT_7D"
        exit_ms = max_exit_ms
        last_closed_price: Decimal | None = prior_5m_close

        curr_open_ms = entry_ms
        is_entry_bar = True
        while True:
            bar = m5_by_open.get(curr_open_ms)
            if bar is None:
                raise SimulationDataGap(
                    f"Missing 5m execution bar at {curr_open_ms} for {symbol} during open trade"
                )

            # 1. Next-open gap stop check (skip on entry bar)
            if not is_entry_bar:
                gapped_stop = (
                    (bar.open <= stop_price) if sign > 0 else (bar.open >= stop_price)
                )
                if gapped_stop:
                    reason = "TRAIL_GAP_STOP" if trail_active else "HARD_GAP_STOP"
                    ex = fill(
                        self.cost,
                        time_ms=bar.open_ms,
                        sign=sign,
                        quantity=qty_init,
                        reference_price=bar.open,
                        reason=reason,
                    )
                    fills.append(ex)
                    exit_reason = reason
                    exit_ms = bar.open_ms
                    worst_price = min(worst_price, bar.open) if sign > 0 else max(worst_price, bar.open)
                    break

            # 2. Deferred open + strictly interior funding crossings (through bar.close_ms - 1)
            fundings.extend(
                cursor.collect_crossing(
                    bar.close_ms - 1,
                    include_upper_boundary=True,
                    sign=sign,
                    quantity=qty_init,
                    last_closed_price=last_closed_price,
                    funding_multiplier=self.funding_multiplier,
                    adverse_funding_only=self.adverse_funding_only,
                )
            )

            # Update bar extremes
            if sign > 0:
                watermark = max(watermark, bar.high)
                worst_price = min(worst_price, bar.low)
                hit_stop = bar.low <= stop_price
                hit_target = (not is_entry_bar) and target_price is not None and bar.high >= target_price
            else:
                watermark = min(watermark, bar.low)
                worst_price = max(worst_price, bar.high)
                hit_stop = bar.high >= stop_price
                hit_target = (not is_entry_bar) and target_price is not None and bar.low <= target_price

            # 3 & 4. Intrabar stop first (CONSERVATIVE_STOP_FIRST), then optional hard target
            if hit_stop and hit_target:
                ambiguous_hit = True
            if hit_stop:
                reason = "TRAIL_STOP" if trail_active else "HARD_STOP"
                ex = fill(
                    self.cost,
                    time_ms=bar.close_ms,
                    sign=sign,
                    quantity=qty_init,
                    reference_price=stop_price,
                    reason=reason,
                )
                fills.append(ex)
                exit_reason = reason
                exit_ms = bar.close_ms
                break
            if hit_target and target_price is not None:
                ex = fill(
                    self.cost,
                    time_ms=bar.close_ms,
                    sign=sign,
                    quantity=qty_init,
                    reference_price=target_price,
                    reason="HARD_TARGET",
                    target=True,
                )
                fills.append(ex)
                exit_reason = "HARD_TARGET"
                exit_ms = bar.close_ms
                break

            last_closed_price = bar.close

            # 5. Time exit / outer boundary exit (collect exact-close funding first)
            if bar.close_ms >= max_exit_ms:
                fundings.extend(
                    cursor.collect_crossing(
                        bar.close_ms,
                        include_upper_boundary=True,
                        sign=sign,
                        quantity=qty_init,
                        last_closed_price=last_closed_price,
                        funding_multiplier=self.funding_multiplier,
                        adverse_funding_only=self.adverse_funding_only,
                    )
                )
                reason = (
                    "TIME_EXIT_7D"
                    if bar.close_ms >= entry_ms + self.config.max_hold_ms
                    else "WINDOW_END"
                )
                ex = fill(
                    self.cost,
                    time_ms=bar.close_ms,
                    sign=sign,
                    quantity=qty_init,
                    reference_price=bar.close,
                    reason=reason,
                )
                fills.append(ex)
                exit_reason = reason
                exit_ms = bar.close_ms
                break

            # 6. Causal 4H-close Chandelier trailing stop update (effective strictly next 5m open)
            if bar.close_ms % WIDTH_4H == 0:
                h4_idx = h4_by_close.get(bar.close_ms)
                mfe_now_r = sign * (watermark - entry_fill.price) / risk_per_base
                if (
                    h4_idx is not None
                    and h4_idx + 1 >= self.config.atr_period_4h + 2
                    and mfe_now_r >= self.config.trail_activate_mfe_r
                ):
                    atr_h4 = atr_series(
                        bars_4h[max(0, h4_idx + 1 - WARMUP_V3) : h4_idx + 1],
                        self.config.atr_period_4h,
                    )[-1]
                    if atr_h4 > ZERO:
                        raw_trail = watermark - sign * self.config.trail_atr_mult * atr_h4
                        cand_stop = round_grid(raw_trail, instrument.tick, up=(sign < 0))
                        # Monotonic ratchet ONLY (never loosen stop)
                        if (sign > 0 and cand_stop > stop_price) or (
                            sign < 0 and cand_stop < stop_price
                        ):
                            stop_price = cand_stop
                            trail_active = True

            curr_open_ms += WIDTH_5M
            is_entry_bar = False

        exit_fills = fills[1:]
        gross_pnl = sum(
            (sign * (f.reference_price - entry_fill.reference_price) * f.quantity for f in exit_fills),
            ZERO,
        )
        total_fees = sum((f.fee for f in fills), ZERO)
        total_slippage = sum((f.slippage for f in fills), ZERO)
        funding_pnl = sum((fc.cashflow for fc in fundings), ZERO)
        net_pnl = gross_pnl - total_fees - total_slippage + funding_pnl
        denom_r = qty_init * risk_per_base
        mfe_r = sign * (watermark - entry_fill.price) / risk_per_base
        mae_r = sign * (worst_price - entry_fill.price) / risk_per_base

        return SimulatedVolCompTrade(
            strategy_id=self.config.strategy_id,
            symbol=symbol,
            direction=direction,
            exit_mode=VOL_COMP_EXIT_MODE,
            decision_ms=decision_ms,
            entry_ms=entry_ms,
            exit_ms=exit_ms,
            entry_price=entry_fill.price,
            initial_stop_price=initial_stop_price,
            final_stop_price=stop_price,
            target_price=target_price,
            risk_per_base=risk_per_base,
            initial_quantity=qty_init,
            fills=tuple(fills),
            funding=tuple(fundings),
            exit_reason=exit_reason,
            trail_activated=trail_active,
            ambiguous_intrabar_hit=ambiguous_hit,
            watermark=watermark,
            mfe_r=mfe_r,
            mae_r=mae_r,
            gross_pnl=gross_pnl,
            fees=total_fees,
            slippage=total_slippage,
            funding_pnl=funding_pnl,
            net_pnl=net_pnl,
            gross_r=gross_pnl / denom_r,
            net_r=net_pnl / denom_r,
            d_stop_bps_at_signal=d_stop_bps_at_signal,
            passed_coil_and_flow_filter=passed_coil_and_flow_filter,
        )


# ---------------------------------------------------------------------------
# Trial #32 Standardized daily_marked_sharpe_summary.json & V2 Gate Evaluator
# ---------------------------------------------------------------------------


@exact
def build_trial32_daily_marked_sharpe_summary(
    series: Sequence[DailyMtmRow],
    *,
    config: VolCompFlowReleaseSimConfig | None = None,
    outer_window: Window,
    entry_window: Window,
    study_id: str = "VOL_COMP_FLOW_RELEASE_V1_STAGE2A",
    partition: str = "OOS_CONTIGUOUS",
    cost_basis: str = DEFAULT_COST_BASIS,
    trial_number: int | None = 32,
    m_global_after: int | None = 32,
    initial_equity_r: Decimal = _DEFAULT_INITIAL_EQUITY_R,
    primary_native_pool: PrimaryNativeDsrPool | None = None,
    sensitivity_pool: AuxiliarySensitivityDsrPool | None = None,
    strategy_id_override: str | None = None,
    spec_hash_override: str | None = None,
    signal_spec_hash_override: str | None = None,
    matched_comparator_spec_hash_override: str | None = None,
    matched_comparator_signal_spec_hash_override: str | None = None,
) -> dict[str, Any]:
    """Build ``QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1`` with seal-bound DSR pools (S2-F03).

    - Primary DSR accepts ONLY a verified ``PrimaryNativeDsrPool`` (loaded fail-closed from
      sealed evidence + canonical ledger when ``primary_native_pool is None``).
    - Any attempt to pass an ``AuxiliarySensitivityDsrPool`` or unverified sequence into
      ``primary_native_pool`` fails closed with ``ResearchError``.
    """
    if not series:
        raise ResearchError("Cannot build daily marked Sharpe summary from an empty MTM series")
    if primary_native_pool is None:
        resolved_primary = verify_and_load_bound_native_sharpe_pool()
    elif isinstance(primary_native_pool, PrimaryNativeDsrPool):
        resolved_primary = primary_native_pool
    else:
        raise ResearchError(
            "primary_native_pool must be a verified PrimaryNativeDsrPool "
            f"(got {type(primary_native_pool).__name__}); sensitivity/legacy pools are forbidden here"
        )
    if sensitivity_pool is not None and not isinstance(sensitivity_pool, AuxiliarySensitivityDsrPool):
        raise ResearchError(
            "sensitivity_pool must be an AuxiliarySensitivityDsrPool "
            f"(got {type(sensitivity_pool).__name__})"
        )

    cfg = config or VolCompFlowReleaseSimConfig()
    ctrl_cfg = build_vol_comp_matched_control_config(cfg)
    ordered = tuple(sorted(series, key=lambda row: row.day_start_ms))
    returns_r = tuple(row.daily_delta_r for row in ordered)
    day_indices = tuple(row.day_index for row in ordered)

    profile = sharpe_profile(returns_r, day_indices=day_indices)
    dd_summary = compute_daily_drawdowns_r(ordered)
    activity = summarize_daily_activity(ordered)

    unann_sr: Decimal | None = profile["sharpe"]
    ann_sr: Decimal | None = None if unann_sr is None else unann_sr * D(365).sqrt()
    n_eff: Decimal | None = profile["n_eff_days"]
    skew: Decimal | None = profile["skewness"]
    kurt: Decimal | None = profile["kurtosis"]

    psr_vs_zero: Decimal | None = None
    if unann_sr is not None and n_eff is not None and n_eff >= D(3) and skew is not None and kurt is not None:
        var_denom = D(1) - skew * unann_sr + ((kurt - D(1)) / D(4)) * (unann_sr**2)
        if var_denom > ZERO:
            z_stat = unann_sr * ((n_eff - D(1)) / var_denom).sqrt()
            psr_vs_zero = D(str(NormalDist().cdf(float(z_stat))))

    valid_prior = resolved_primary.sharpes
    dsr_value: Decimal | None = None
    dsr_bench: Decimal | None = None
    dsr_status = DSR_STATUS_UNAVAILABLE
    dsr_reason: str | None = (
        f"Need >= 2 compatible prior marked daily Sharpe summaries; observed {len(valid_prior)}."
    )
    if m_global_after is not None and m_global_after >= 2 and len(valid_prior) >= 2 and unann_sr is not None:
        dsr_out = deflated_sharpe_ratio(profile, valid_prior, m_global_after)
        dsr_value = dsr_out["value"]
        dsr_bench = dsr_out["benchmark_daily_sharpe"]
        if dsr_value is not None:
            dsr_status = DSR_STATUS_COMPUTED
            dsr_reason = None

    # Strictly isolated auxiliary sensitivity DSR (never mixed into primary_native_pool)
    sens_block: dict[str, Any] | None = None
    if sensitivity_pool is not None:
        valid_sens = sensitivity_pool.sharpes
        dsr_sens_value: Decimal | None = None
        dsr_sens_bench: Decimal | None = None
        if m_global_after is not None and m_global_after >= 2 and len(valid_sens) >= 2 and unann_sr is not None:
            sens_out = deflated_sharpe_ratio(profile, valid_sens, m_global_after)
            dsr_sens_value = sens_out["value"]
            dsr_sens_bench = sens_out["benchmark_daily_sharpe"]
        sens_block = {
            "pool_kind": sensitivity_pool.pool_kind,
            "observed_prior_sharpes": len(valid_sens),
            "reconstructed_trial_ids": [r.trial_id for r in sensitivity_pool.reconstructed_entries],
            "dsr_value": canonical_decimal_str(dsr_sens_value),
            "benchmark_daily_sharpe": canonical_decimal_str(dsr_sens_bench),
        }

    return {
        "schema_version": DAILY_MARKED_SHARPE_SCHEMA_VERSION,
        "trial_number": trial_number,
        "m_global_after": m_global_after,
        "study_id": study_id,
        "strategy_id": strategy_id_override or cfg.strategy_id,
        "spec_hash": spec_hash_override or build_vol_comp_sim_spec(cfg).spec_hash,
        "signal_spec_hash": signal_spec_hash_override or cfg.signal_spec_hash,
        "matched_comparator_spec_hash": (
            matched_comparator_spec_hash_override or build_vol_comp_sim_spec(ctrl_cfg).spec_hash
        ),
        "matched_comparator_signal_spec_hash": (
            matched_comparator_signal_spec_hash_override or ctrl_cfg.signal_spec_hash
        ),
        "partition": partition,
        "window_start_ms": outer_window.start_ms,
        "window_end_ms": outer_window.end_ms,
        "entry_window_start_ms": entry_window.start_ms,
        "entry_window_end_ms": entry_window.end_ms,
        "return_basis": DAILY_RETURN_BASIS,
        "initial_equity_r": canonical_decimal_str(initial_equity_r),
        "unit_risk_r": "1",
        "daily_return_units": DAILY_RETURN_UNITS,
        "cost_basis": cost_basis,
        "admitted_utc_days": activity.admitted_utc_days,
        "nonzero_mtm_days": activity.nonzero_mtm_days,
        "active_position_days": activity.active_position_days,
        "open_at_close_days": activity.open_at_close_days,
        "active_event_days": activity.active_event_days,
        "active_position_or_event_days": activity.active_position_or_event_days,
        "bartlett_n_eff_days": canonical_decimal_str(n_eff),
        "unannualized_daily_sharpe": canonical_decimal_str(unann_sr),
        "annualized_mtm_sharpe_sqrt365": canonical_decimal_str(ann_sr),
        "skewness": canonical_decimal_str(skew),
        "non_excess_kurtosis": canonical_decimal_str(kurt),
        "psr_vs_zero": canonical_decimal_str(psr_vs_zero),
        "marked_max_drawdown_r": canonical_decimal_str(dd_summary.marked_max_drawdown_r),
        "realized_max_drawdown_r": canonical_decimal_str(dd_summary.realized_max_drawdown_r),
        "compatible_prior_summaries_count": len(valid_prior),
        "primary_dsr_pool_kind": resolved_primary.pool_kind,
        "primary_dsr_ledger_sha256": resolved_primary.ledger_sha256,
        "bound_native_artifacts": [e.to_provenance_dict() for e in resolved_primary.entries],
        "dsr_status": dsr_status,
        "dsr_value": canonical_decimal_str(dsr_value),
        "dsr_benchmark_daily_sharpe": canonical_decimal_str(dsr_bench),
        "dsr_reason": dsr_reason,
        "dsr_sensitivity_with_trial20": sens_block,
        "daily_returns_r_sha256": canonical_daily_returns_sha256(ordered),
    }


@exact
def evaluate_trial32_stage2a_disposition(
    *,
    base_mean_net_r: Decimal | None,
    stress_1_5x_mean_net_r: Decimal | None,
    adverse_only_sum_net_r: Decimal,
    paired_mean_daily_diff_r: Decimal,
    positive_quarters_count: int,
    positive_symbols_count: int,
    positive_loso_count: int,
    l1wo_mean_net_r: Decimal | None,
    marked_max_drawdown_r: Decimal,
    window_end_exits: int,
    boundary_violations: int,
    holdout_reads: int,
    oi_rows_read: int,
    signal_parity_ok: bool,
) -> dict[str, Any]:
    """Evaluate exact Trial #32 V2 9/9 economic + 5/5 validity disposition matrix."""
    validity_checks = {
        "window_end_zero": window_end_exits == 0,
        "boundary_violations_zero": boundary_violations == 0,
        "holdout_reads_zero": holdout_reads == 0,
        "oi_rows_read_zero": oi_rows_read == 0,
        "signal_parity_exact": signal_parity_ok,
    }
    if not all(validity_checks.values()):
        raise ResearchError(f"Invalid Trial #32 replay failed validity guards: {validity_checks}")

    l2_pass_gates = {
        "base_mean_net_r_ge_0_05": base_mean_net_r is not None and base_mean_net_r >= L2_PASS_MIN_BASE_MEAN_R,
        "stress_1_5x_mean_net_r_gt_0": stress_1_5x_mean_net_r is not None and stress_1_5x_mean_net_r > ZERO,
        "paired_daily_diff_mean_gt_0": paired_mean_daily_diff_r > ZERO,
        "adverse_only_funding_net_r_gt_0": adverse_only_sum_net_r > ZERO,
        "positive_quarters_ge_4_of_6": positive_quarters_count >= L2_PASS_MIN_POSITIVE_QUARTERS,
        "positive_symbols_ge_2_of_3": positive_symbols_count >= L2_PASS_MIN_POSITIVE_SYMBOLS,
        "positive_loso_ge_2_of_3": positive_loso_count >= L2_PASS_MIN_POSITIVE_LOSO,
        "l1wo_gt_0": l1wo_mean_net_r is not None and l1wo_mean_net_r > ZERO,
        "marked_max_dd_r_le_12": marked_max_drawdown_r <= L2_PASS_MAX_MTM_DD_R,
    }
    exploratory_gates = {
        "base_mean_net_r_ge_0_02": base_mean_net_r is not None and base_mean_net_r >= EXPLORATORY_MIN_BASE_MEAN_R,
        "stress_1_5x_mean_net_r_gt_0": stress_1_5x_mean_net_r is not None and stress_1_5x_mean_net_r > ZERO,
        "positive_quarters_ge_4_of_6": positive_quarters_count >= EXPLORATORY_MIN_POSITIVE_QUARTERS,
        "positive_symbols_ge_2_of_3": positive_symbols_count >= EXPLORATORY_MIN_POSITIVE_SYMBOLS,
        "l1wo_gt_0": l1wo_mean_net_r is not None and l1wo_mean_net_r > ZERO,
        "marked_max_dd_r_le_15": marked_max_drawdown_r <= EXPLORATORY_MAX_MTM_DD_R,
    }

    if all(l2_pass_gates.values()):
        disposition = DISPOSITION_L2_PASS
    elif all(exploratory_gates.values()):
        disposition = DISPOSITION_EXPLORATORY_PROMISING
    else:
        disposition = DISPOSITION_L2_FAIL

    return {
        "disposition": disposition,
        "validity_checks": validity_checks,
        "l2_pass_gates": l2_pass_gates,
        "l2_pass_failed_gates": [k for k, v in l2_pass_gates.items() if not v],
        "exploratory_gates": exploratory_gates,
        "exploratory_failed_gates": [k for k, v in exploratory_gates.items() if not v],
    }


# ---------------------------------------------------------------------------
# Outcome-Blind Head-to-Head Orthogonality & Stop-Floor Screen (0 Returns)
# ---------------------------------------------------------------------------


@exact
def run_trial32_outcome_blind_orthogonality_screen(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
) -> dict[str, Any]:
    """Run 0-trial, strictly outcome-blind Trial #32 orthogonality & stop-floor screen.

    Hard invariants:
    - ``trials_spent = 0``, ``outcome_prices_read = 0``, ``holdout_reads = 0``, ``oi_rows_read = 0``.
    - Queries ONLY ``1d``, ``4h``, ``1h`` klines and ``funding`` up to ``2026-05-01T00:00:00Z``
      from read-only ``dev_research.sqlite`` (NEVER queries ``5m`` bars; NEVER computes returns).
    """
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)
    # Validate DEV_ONLY role/manifest via _open_readonly_dev_sqlite, then close it immediately
    # and run all audited queries strictly through OutcomeBlindSQLiteGuard's self-owned connection.
    meta_conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    meta_conn.close()
    with OutcomeBlindSQLiteGuard(
        Path(sqlite_path), max_allowed_ms=HOLDOUT_START_MS, strict_less_than_cut=True
    ) as sql_guard:
        bars_1d_by_sym: dict[str, tuple[Kline, ...]] = {}
        bars_4h_by_sym: dict[str, tuple[Kline, ...]] = {}
        bars_1h_by_sym: dict[str, tuple[Kline, ...]] = {}
        funding_by_sym: dict[str, tuple[Funding, ...]] = {}
        for sym in FLOW_TREND_UNIVERSE:
            for frame, target in (
                ("1d", bars_1d_by_sym),
                ("4h", bars_4h_by_sym),
                ("1h", bars_1h_by_sym),
            ):
                rows = sql_guard.execute_blind_query(
                    "SELECT * FROM klines WHERE symbol = ? AND frame = ? "
                    "AND available_ms < ? ORDER BY open_ms ASC",
                    (sym, frame, HOLDOUT_START_MS),
                    expected_table="klines",
                )
                target[sym] = tuple(_decode("klines", r) for r in rows)
            f_rows = sql_guard.execute_blind_query(
                "SELECT symbol, funding_time_ms, available_ms, rate, interval_hours, "
                "availability_basis FROM funding WHERE symbol = ? AND funding_time_ms < ? "
                "ORDER BY funding_time_ms ASC",
                (sym, HOLDOUT_START_MS),
                expected_table="funding",
            )
            funding_by_sym[sym] = tuple(
                Funding(
                    symbol=r["symbol"],
                    funding_time_ms=r["funding_time_ms"],
                    available_ms=r["available_ms"],
                    rate=r["rate"],
                    mark_price=None,
                    interval_hours=r["interval_hours"],
                    availability_basis=r["availability_basis"],
                )
                for r in f_rows
            )
        sql_provenance = sql_guard.provenance_report()

    # Anchor 1: Trial #30 FLOW_VOL_TREND_V1 (240h max hold)
    flow_cfg = FlowVolTrendConfig()
    flow_plan = swing_macro_contiguous_plan(max_hold_ms=flow_cfg.max_hold_ms)
    flow_anchor_oos: list[tuple[str, int, str]] = []

    # Anchor 2: Trial #31 CROWDING_EXHAUSTION_SWING_REV_V1 (120h max hold, L2_PASS)
    cr_cfg = CrowdingExhaustionRevConfig()
    cr_plan = swing_macro_contiguous_plan(max_hold_ms=cr_cfg.max_hold_ms)
    cr_anchor_oos: list[tuple[str, int, str]] = []

    for sym in FLOW_TREND_UNIVERSE:
        b1d = bars_1d_by_sym[sym]
        b4h = bars_4h_by_sym[sym]
        fund = funding_by_sym[sym]
        d1_closes = [b.close_ms for b in b1d]
        f_avail = [f.available_ms for f in fund]
        req_f = flow_cfg.indicator_window_4h
        req_f_1d = max(WARMUP_V3, flow_cfg.barrier_window_1d)
        req_c = cr_cfg.required_4h_bars
        for idx, bar in enumerate(b4h):
            d_ms = bar.close_ms
            if d_ms < flow_plan.oos_outer_window.start_ms:
                continue
            d1_end = bisect_right(d1_closes, d_ms)
            if d1_end < WARMUP_V3:
                continue
            if idx + 1 >= req_f and flow_plan.oos_entry_window.contains(d_ms):
                ms_f = MarketSlice(
                    sym,
                    d_ms,
                    {
                        "1d": b1d[max(0, d1_end - req_f_1d) : d1_end],
                        "4h": b4h[idx + 1 - req_f : idx + 1],
                    },
                )
                ev_f = evaluate_flow_vol_trend_signal(ms_f, config=flow_cfg, compute_barrier=False)
                if ev_f.eligible and ev_f.direction is not None:
                    flow_anchor_oos.append((sym, d_ms, ev_f.direction))
            if idx + 1 >= req_c and cr_plan.oos_entry_window.contains(d_ms):
                f_end = bisect_right(f_avail, d_ms)
                if f_end >= cr_cfg.funding_baseline_settles:
                    ms_c = MarketSlice(
                        sym,
                        d_ms,
                        {"1d": b1d[d1_end - WARMUP_V3 : d1_end], "4h": b4h[idx + 1 - req_c : idx + 1]},
                        funding=fund[f_end - cr_cfg.funding_baseline_settles : f_end],
                    )
                    ev_c = evaluate_crowding_exhaustion_rev_signal(ms_c, config=cr_cfg)
                    if ev_c.eligible and ev_c.direction is not None:
                        cr_anchor_oos.append((sym, d_ms, ev_c.direction))

    def _screen_candidate(
        *,
        strategy_id: str,
        spec_hash: str,
        max_hold_hours: int,
        primary_frame: str,
        h4_window: int,
        evaluator: Any,
    ) -> dict[str, Any]:
        max_hold_ms = max_hold_hours * HOUR
        plan = swing_macro_contiguous_plan(max_hold_ms=max_hold_ms)
        part_data: dict[str, dict[str, Any]] = {}
        oos_raw_triples: list[tuple[str, int, str]] = []
        oos_debounced_triples: list[tuple[str, int, str]] = []
        for part_name, entry_win, outer_win in (
            ("OOS", plan.oos_entry_window, plan.oos_outer_window),
            ("DEV", plan.dev_entry_window, plan.dev_outer_window),
        ):
            core_cnt = 0
            elig_events: list[dict[str, Any]] = []
            stops_core: list[Decimal] = []
            stops_elig: list[Decimal] = []
            too_tight = 0
            too_wide = 0
            for sym in FLOW_TREND_UNIVERSE:
                b1d = bars_1d_by_sym[sym]
                b4h = bars_4h_by_sym[sym]
                b1h = bars_1h_by_sym[sym]
                d1_closes = [b.close_ms for b in b1d]
                h4_closes = [b.close_ms for b in b4h]
                primary_bars = b1h if primary_frame == "1h" else b4h
                for idx, bar in enumerate(primary_bars):
                    d_ms = bar.close_ms
                    if d_ms < entry_win.start_ms or d_ms >= entry_win.end_ms:
                        continue
                    if not verify_swing_macro_entry_boundary(
                        d_ms, partition=part_name, max_hold_ms=max_hold_ms, plan=plan
                    ):
                        raise ResearchError(f"Entry boundary violation at {d_ms} in {part_name}")
                    d1_end = bisect_right(d1_closes, d_ms)
                    if d1_end < WARMUP_V3:
                        continue
                    if primary_frame == "1h":
                        h4_end = bisect_right(h4_closes, d_ms)
                        if h4_end < WARMUP_V3 or idx < 4:
                            continue
                        ms_slice = MarketSlice(
                            sym,
                            d_ms,
                            {
                                "1d": b1d[d1_end - WARMUP_V3 : d1_end],
                                "4h": b4h[h4_end - WARMUP_V3 : h4_end],
                                "1h": b1h[idx - 3 : idx + 1],
                            },
                        )
                    else:
                        if idx + 1 < h4_window:
                            continue
                        ms_slice = MarketSlice(
                            sym,
                            d_ms,
                            {
                                "1d": b1d[d1_end - WARMUP_V3 : d1_end],
                                "4h": b4h[idx + 1 - h4_window : idx + 1],
                            },
                        )
                    ev = evaluator(ms_slice)
                    if ev.passed_core_rules_before_corridor and ev.direction is not None:
                        core_cnt += 1
                        if ev.d_stop_bps is not None:
                            stops_core.append(ev.d_stop_bps)
                        if not ev.passed_stop_corridor:
                            if "VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT" in ev.reasons:
                                too_tight += 1
                            elif "VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE" in ev.reasons:
                                too_wide += 1
                        if ev.eligible:
                            if ev.d_stop_bps is not None:
                                stops_elig.append(ev.d_stop_bps)
                            q_label = None
                            if part_name == "OOS":
                                for ql, qwin in plan.quarters:
                                    if qwin.contains(d_ms):
                                        q_label = ql
                                        break
                            elig_events.append(
                                {
                                    "symbol": sym,
                                    "decision_ms": d_ms,
                                    "direction": ev.direction,
                                    "quarter": q_label,
                                    "block_14d": (d_ms - entry_win.start_ms) // (14 * DAY),
                                }
                            )
            deb_48 = _debounce_event_dicts(elig_events, 48 * HOUR, plan=plan, part_name=part_name)
            deb_mh = _debounce_event_dicts(elig_events, max_hold_ms, plan=plan, part_name=part_name)
            pass_rate = (
                str((D(len(elig_events)) / D(core_cnt)).quantize(D("0.0001")))
                if core_cnt > 0
                else "0.0000"
            )
            if part_name == "OOS":
                oos_raw_triples = [(e["symbol"], e["decision_ms"], e["direction"]) for e in elig_events]
                oos_debounced_triples = [
                    (e["symbol"], e["decision_ms"], e["direction"]) for e in deb_mh["events_kept"]
                ]
            part_data[part_name] = {
                "core_triggers_before_corridor": core_cnt,
                "eligible_raw": len(elig_events),
                "corridor_pass_rate": pass_rate,
                "veto_too_tight": too_tight,
                "veto_too_wide": too_wide,
                "stops_core_bps": _summarize_stops(stops_core),
                "stops_eligible_bps": _summarize_stops(stops_elig),
                "debounced_48h": {k: v for k, v in deb_48.items() if k != "events_kept"},
                "debounced_max_hold": {k: v for k, v in deb_mh.items() if k != "events_kept"},
            }

        # Causal invariance probe across all 3 universe symbols
        inv_by_sym: dict[str, Any] = {}
        min_idx = 200 if primary_frame == "1h" else max(h4_window + 5, 160)
        for sym in FLOW_TREND_UNIVERSE:
            inv_by_sym[sym] = _verify_candidate_causal_invariance(
                symbol=sym,
                bars_1d=bars_1d_by_sym[sym],
                bars_4h=bars_4h_by_sym[sym],
                bars_1h=bars_1h_by_sym[sym] if primary_frame == "1h" else None,
                funding=None,
                evaluator=evaluator,
                primary_frame=primary_frame,
                min_primary_idx=min_idx,
                h4_window=h4_window,
            )
        inv_passed = all(v["passed"] for v in inv_by_sym.values())

        orth_vs_crowding_raw = compute_precut_interval_orthogonality(
            oos_raw_triples,
            cr_anchor_oos,
            candidate_max_hold_ms=max_hold_ms,
            anchor_max_hold_ms=CR_MAX_HOLD_HOURS * HOUR,
        )
        orth_vs_crowding_deb = compute_precut_interval_orthogonality(
            oos_debounced_triples,
            cr_anchor_oos,
            candidate_max_hold_ms=max_hold_ms,
            anchor_max_hold_ms=CR_MAX_HOLD_HOURS * HOUR,
        )
        orth_vs_flow_raw = compute_precut_interval_orthogonality(
            oos_raw_triples,
            flow_anchor_oos,
            candidate_max_hold_ms=max_hold_ms,
            anchor_max_hold_ms=flow_cfg.max_hold_ms,
        )

        oos_d48 = part_data["OOS"]["debounced_48h"]
        oos_dmh = part_data["OOS"]["debounced_max_hold"]
        l1_gates = {
            "causal_invariance_passed": inv_passed,
            f"oos_debounced_48h_ge_{L1_MIN_OPPORTUNITIES_PRAGMATIC}": oos_d48["total"]
            >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
            f"oos_debounced_max_hold_ge_{L1_MIN_OPPORTUNITIES_PRAGMATIC}": oos_dmh["total"]
            >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
            f"oos_active_quarters_ge_{L1_MIN_ACTIVE_QUARTERS}": (oos_d48["active_quarters"] or 0)
            >= L1_MIN_ACTIVE_QUARTERS,
            f"oos_active_symbols_eq_{L1_MIN_ACTIVE_SYMBOLS}": oos_d48["active_symbols"]
            >= L1_MIN_ACTIVE_SYMBOLS,
            f"oos_active_14d_blocks_ge_{L1_MIN_ACTIVE_14D_BLOCKS}": oos_d48["active_14d_blocks"]
            >= L1_MIN_ACTIVE_14D_BLOCKS,
            "corridor_pass_rate_ge_0_60": D(part_data["OOS"]["corridor_pass_rate"]) >= D("0.60"),
        }

        return {
            "strategy_id": strategy_id,
            "spec_hash": spec_hash,
            "max_hold_hours": max_hold_hours,
            "causal_invariance": {"passed": inv_passed, "by_symbol": inv_by_sym},
            "oos_contiguous": part_data["OOS"],
            "dev_reference": part_data["DEV"],
            "orthogonality_vs_crowding_trial31_raw": orth_vs_crowding_raw,
            "orthogonality_vs_crowding_trial31_debounced": orth_vs_crowding_deb,
            "orthogonality_vs_flow_trial30_raw": orth_vs_flow_raw,
            "l1_readiness_gates": l1_gates,
            "l1_readiness_pass": all(l1_gates.values()),
        }

    # Screen Candidate A (VOL_COMP_FLOW_RELEASE_V1) + its Matched Control
    vc_cfg = VolCompFlowReleaseSimConfig(enable_coil_and_flow_filter=True)
    vc_ctrl_cfg = build_vol_comp_matched_control_config(vc_cfg)
    vc_res = _screen_candidate(
        strategy_id=VOL_COMP_STRATEGY_ID,
        spec_hash=build_vol_comp_sim_spec(vc_cfg).spec_hash,
        max_hold_hours=vc_cfg.max_hold_hours,
        primary_frame="4h",
        h4_window=vc_cfg.required_4h_bars,
        evaluator=lambda ms: evaluate_vol_comp_entry_signal(ms, config=vc_cfg),
    )
    vc_ctrl_res = _screen_candidate(
        strategy_id=VOL_COMP_CONTROL_ID,
        spec_hash=build_vol_comp_sim_spec(vc_ctrl_cfg).spec_hash,
        max_hold_hours=vc_ctrl_cfg.max_hold_hours,
        primary_frame="4h",
        h4_window=vc_ctrl_cfg.required_4h_bars,
        evaluator=lambda ms: evaluate_vol_comp_entry_signal(ms, config=vc_ctrl_cfg),
    )

    # Screen S02-V2 (corridor-gated baseline) & S02-V2-ATR-FLOOR (causal stop-floor extension)
    s02_corr_cfg = S02V2AuditConfig(enforce_stop_corridor=True)
    s02_corr_res = _screen_candidate(
        strategy_id=S02_V2_STRATEGY_ID,
        spec_hash=build_s02_v2_spec(s02_corr_cfg).spec_hash,
        max_hold_hours=S02_V2_MAX_HOLD_HOURS,
        primary_frame="1h",
        h4_window=WARMUP_V3,
        evaluator=lambda ms: evaluate_s02_v2_signal(ms, config=s02_corr_cfg),
    )
    s02_floor_spec = S02V2CausalStopFloorSpec()
    s02_floor_meta = build_s02_v2_causal_stop_floor_spec(s02_floor_spec)
    s02_floor_res = _screen_candidate(
        strategy_id=S02_V2_ATR_FLOOR_STRATEGY_ID,
        spec_hash=str(s02_floor_meta["spec_sha256"]),
        max_hold_hours=s02_floor_spec.max_hold_hours,
        primary_frame="1h",
        h4_window=WARMUP_V3,
        evaluator=lambda ms: evaluate_s02_v2_atr_floor_signal(ms, floor_spec=s02_floor_spec),
    )

    return {
        "schema_version": TRIAL32_SCREEN_SCHEMA_VERSION,
        "governance": {
            "trials_spent": 0,
            "outcome_prices_read": sql_provenance["outcome_prices_read"],
            "m5_bars_read": sql_provenance["m5_bars_read"],
            "holdout_reads": sql_provenance["post_cut_rows_read"],
            "oi_rows_read": sql_provenance["oi_rows_read"],
            "holdout_status": "LOCKED",
            "sql_authorizer_installed": sql_provenance["authorizer_installed"],
        },
        "sql_query_provenance": sql_provenance,
        "store_metadata": meta,
        "anchors": {
            "trial30_flow_vol_trend_v1_oos_raw_count": len(flow_anchor_oos),
            "trial31_crowding_rev_v1_oos_raw_count": len(cr_anchor_oos),
            "trial31_crowding_signal_spec_hash": build_crowding_exhaustion_rev_spec().spec_hash,
        },
        "candidates": {
            VOL_COMP_STRATEGY_ID: vc_res,
            VOL_COMP_CONTROL_ID: vc_ctrl_res,
            S02_V2_STRATEGY_ID: s02_corr_res,
            S02_V2_ATR_FLOOR_STRATEGY_ID: s02_floor_res,
        },
    }


__all__ = [
    "CANONICAL_INSTRUMENTS",
    "DISPOSITION_EXPLORATORY_PROMISING",
    "DISPOSITION_L2_FAIL",
    "DISPOSITION_L2_PASS",
    "PRIOR_NATIVE_SHARPES_FOR_TRIAL32",
    "PRIOR_NATIVE_TRIAL30_SHARPE",
    "PRIOR_NATIVE_TRIAL31_SHARPE",
    "PRIOR_RECONSTRUCTED_TRIAL20_SHARPE",
    "PRIOR_SENSITIVITY_SHARPES_FOR_TRIAL32",
    "S02_V2_ATR_FLOOR_EXIT_TAXONOMY",
    "TRIAL32_1_5X_FRICTION_COSTS",
    "TRIAL32_2_0X_FRICTION_COSTS",
    "TRIAL32_BASE_COSTS",
    "TRIAL32_PREP_SCHEMA_VERSION",
    "TRIAL32_SCREEN_SCHEMA_VERSION",
    "TRIAL32_TIER3_COSTS",
    "VOL_COMP_CONTROL_ID",
    "VOL_COMP_EXIT_MODE",
    "VOL_COMP_EXIT_TAXONOMY",
    "VOL_COMP_LOCKED_SIGNAL_SPEC_HASH",
    "ExitReasonTaxonomy",
    "OutcomeBlindSQLiteGuard",
    "SimulatedVolCompTrade",
    "VolCompFlowReleaseSimConfig",
    "VolCompFlowReleaseSimulator",
    "VolCompSignalEvaluation",
    "VolCompSimulationResult",
    "build_trial32_daily_marked_sharpe_summary",
    "build_trial32_daily_mtm_series",
    "build_vol_comp_matched_control_config",
    "build_vol_comp_signal_spec",
    "build_vol_comp_sim_spec",
    "evaluate_s02_v2_atr_floor_signal",
    "evaluate_trial32_stage2a_disposition",
    "evaluate_vol_comp_entry_signal",
    "run_trial32_outcome_blind_orthogonality_screen",
    "vol_comp_contiguous_plan",
]
