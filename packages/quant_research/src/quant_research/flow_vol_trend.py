"""Rank #2 FLOW_VOL_TREND_V1 (+ Switchable Strong-Resistance Exit) & Rank #3 N2-HEDGED Stage 0 Audit.

Pure-stdlib + internal ``quant_core`` / ``quant_research`` offline engineering module
for QUANT v1.5 (0 trials, 0 real forward return/PnL computation, ``HOLDOUT = LOCKED``):

1. **``FLOW_VOL_TREND_V1`` (Locked 4-Rule Core Entry + ``SL_VOL_FLOOR`` + ``SIMPLE_CHANDELIER_V1``):**
   - Universe: ``BTCUSDT``, ``ETHUSDT``, ``SOLUSDT`` on finalized ``4h`` closes,
     ``+5m`` delayed open (``NEXT_BAR_OPEN``, ``entry_delay_bars = 1``).
   - Entry rules:
     1. Volatility expansion: ``close > EMA_20(4h) + 1.5 * ATR_14(4h)`` (LONG) or
        ``< EMA_20(4h) - 1.5 * ATR_14(4h)`` (SHORT).
     2. Order-flow confirmation: trailing 8h taker-buy imbalance
        ``TBI_8h = sum_2(taker_buy_quote_vol) / sum_2(quote_vol) - 0.50 >= +0.03`` (LONG)
        or ``<= -0.03`` (SHORT). Matched control omits ONLY ``TBI_8h``.
     3. Volume surge: ``quote_vol_4h >= 1.5 * median_20(quote_vol_4h)``.
     4. Regime filter: exclude ONLY ``RegimeRouterV3`` State F (``SHOCK_DISLOCATION``)
        (fail-closed on ``INSUFFICIENT_WARMUP`` / ``UNKNOWN``; retains natural ``Q6`` exposure).
   - Initial hard stop ``d_stop = 2.5 * ATR_14(4h)`` gated by ``VETO_OUT_OF_BOUNDS``
     corridor ``[260 bps, 800 bps]``.
   - Primary Trial #1 exit (``SimpleChandelierV1Exit``): ``0%`` fixed TP, zero BE below
     ``MFE_R = 1.50``; once ``MFE_R >= 1.50`` on a finalized 4H close, activate monotonic
     4H Chandelier ``W(t) -/+ 3.0 * ATR_14(4h)`` (effective strictly next bar), max hold
     ``21d`` (``504h``).
   - Partitioning: ``SWING_MACRO_CONTIGUOUS`` (``504h`` outer-wall purge at ``DEV->OOS``
     and ``OOS->HOLDOUT``, ``Q1..Q6`` quarterly attribution, ``14d`` non-overlapping blocks).

2. **Switchable Trial #2 Exit Variant (``StrongResistanceFrontRunExit``):**
   - Strictly separate from Primary Trial #1.
   - Causal strong resistance/support via 1D/4H multi-touch structural pivot cluster +
     ``OHLC Range-based Volume Profile Proxy`` High-Volume Node (HVN) over trailing finalized bars only.
   - Entry-filter diagnostic flags barriers ``< 0.8R`` ahead.
   - When a strong barrier sits in ``[1.0R, 1.8R]`` ahead: places resting Maker partial TP
     (``55%``, strict trade-through ``>= max(tick, 1bp)``, ``0.25 * ATR_4h`` front-run buffer)
     and trails remaining ``45%`` with breakeven + ``SIMPLE_CHANDELIER_V1``; otherwise runs
     ``100%`` ``SIMPLE_CHANDELIER_V1``.

3. **Role 3 Quadratic Correlation-Variance Portfolio Sizing Helper:**
   - Trailing ``30d`` (``180`` 4H returns) correlation matrix strictly aligned on exact common
     ``close_ms`` with ``15%`` shrinkage toward ``0.85``, true direction-adjusted signed
     correlation ``rho_signed(i, j) = s_i * s_j * rho_ij``, zero fallback hedge credit,
     fail-closed PSD & variance validation on the final effective signed matrix, simultaneous
     batch scaling, and exact closed-form staggered marginal variance budget solver. Strictly
     separate from unthrottled ``1.0R`` unit evaluation.

4. **0-Trial Read-Only Scanners (``dev_research.sqlite``, ``mode=ro&immutable=1``):**
   - ``run_flow_vol_trend_l1_scan``: pre-cut L1 feasibility on Contiguous OOS vs DEV (0 returns).
   - ``run_n2_hedged_stage0_funding_audit``: ``N2-HEDGED`` funding-table-only persistence audit
     (0 price reads, 0 kline reads, 0 returns) against VIP0 ``36 bps`` gate.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from quant_research.strategy_lab.regime_router_v3 import (
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeSnapshotV3,
    RegimeStateV3,
)
from quant_core.strategy_contracts import StrategyEvaluationInput

from ._common import (
    DAY,
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    exact,
    timestamp,
)
from .baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from .causal import atr_series, ema, pivots, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill, funding_cashflow
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, MarketTape, _decode
from .funding import Cadence
from .interfaces import StrategySpec
from .metrics import percentile
from .records import Funding, Kline, LookaheadError, MarketSlice
from .simulator import SimulationDataGap
from .validation import Window, guard_research_window, utc_ms

# ---------------------------------------------------------------------------
# Identity, Governance & Locked Constants
# ---------------------------------------------------------------------------

FLOW_TREND_SCHEMA_VERSION = "QUANT_RESEARCH_FLOW_VOL_TREND_V1"
FLOW_TREND_STRATEGY_ID = "FLOW_VOL_TREND_V1"
FLOW_TREND_CONTROL_ID = "FLOW_VOL_TREND_NO_FLOW_CONTROL_V1"
FLOW_TREND_VERSION = "1"
FLOW_TREND_UNIVERSE: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

WIDTH_5M = FRAMES["5m"]
WIDTH_4H = FRAMES["4h"]
WIDTH_1D = FRAMES["1d"]

# Partition boundaries (SWING_MACRO_CONTIGUOUS: 504h outer-wall purge ONLY)
WARMUP_START_ISO = "2023-09-01T00:00:00Z"
DEV_START_ISO = "2023-11-01T00:00:00Z"
OOS_RAW_START_ISO = "2024-11-01T00:00:00Z"
HOLDOUT_START_ISO = "2026-05-01T00:00:00Z"

WARMUP_START_MS = utc_ms(WARMUP_START_ISO)
DEV_START_MS = utc_ms(DEV_START_ISO)
OOS_RAW_START_MS = utc_ms(OOS_RAW_START_ISO)
HOLDOUT_START_MS = utc_ms(HOLDOUT_START_ISO)

MAX_HOLD_HOURS = 504  # 21 days
MAX_HOLD_MS = MAX_HOLD_HOURS * HOUR
OUTER_PURGE_MS = MAX_HOLD_MS  # 504h outer-wall purge
BLOCK_WIDTH_DAYS = 14
BLOCK_WIDTH_MS = BLOCK_WIDTH_DAYS * DAY

QUARTER_BOUNDARIES_ISO: tuple[tuple[str, str, str], ...] = (
    ("Q1", "2024-11-01T00:00:00Z", "2025-02-01T00:00:00Z"),
    ("Q2", "2025-02-01T00:00:00Z", "2025-05-01T00:00:00Z"),
    ("Q3", "2025-05-01T00:00:00Z", "2025-08-01T00:00:00Z"),
    ("Q4", "2025-08-01T00:00:00Z", "2025-11-01T00:00:00Z"),
    ("Q5", "2025-11-01T00:00:00Z", "2026-02-01T00:00:00Z"),
    ("Q6", "2026-02-01T00:00:00Z", "2026-05-01T00:00:00Z"),
)

# Locked 4 core entry constants
EMA_PERIOD_4H = 20
ATR_PERIOD_4H = 14
EXPANSION_ATR_MULT = D("1.5")
TBI_LOOKBACK_BARS_4H = 2  # trailing 8h
TBI_THRESHOLD = D("0.03")
VOL_MEDIAN_LOOKBACK_BARS_4H = 20
VOL_SURGE_MULT = D("1.5")

# Stop corridor & SIMPLE_CHANDELIER_V1 constants
STOP_ATR_MULT = D("2.5")
STOP_CORRIDOR_MIN_BPS = D("260")
STOP_CORRIDOR_MAX_BPS = D("800")
CHANDELIER_ACTIVATE_MFE_R = D("1.50")
CHANDELIER_ATR_MULT = D("3.0")

# Switchable StrongResistanceFrontRunExit constants (strictly Trial #2 A/B)
EXIT_MODE_SIMPLE_CHANDELIER = "SIMPLE_CHANDELIER_V1"
EXIT_MODE_STRONG_RESISTANCE = "STRONG_RESISTANCE_FRONT_RUN_V1"
VALID_EXIT_MODES: frozenset[str] = frozenset(
    {EXIT_MODE_SIMPLE_CHANDELIER, EXIT_MODE_STRONG_RESISTANCE}
)
BARRIER_LOOKBACK_4H = 120  # 20d causal trailing window
BARRIER_LOOKBACK_1D = 60  # 60d causal trailing window
BARRIER_PIVOT_LAG = 2
BARRIER_CLUSTER_TOL_ATR = D("0.50")
BARRIER_TOUCH_BAND_ATR = D("0.25")
BARRIER_MIN_TOUCHES = 2
BARRIER_VP_BINS = 40
BARRIER_HVN_MULT = D("1.50")
BARRIER_CONFLUENCE_ATR = D("0.75")
BARRIER_WARN_LT_R = D("0.80")
BARRIER_PARTIAL_MIN_R = D("1.00")
BARRIER_PARTIAL_MAX_R = D("1.80")
BARRIER_FRONT_RUN_ATR = D("0.25")
BARRIER_PARTIAL_FRACTION = D("0.55")
MAKER_TRADE_THROUGH_MIN_BPS = D("1")  # >= max(tick, 1bp)
HVN_METHOD_LABEL = "OHLC Range-based Volume Profile Proxy"

# Role 3 Quadratic Correlation-Variance Sizing constants
CORR_LOOKBACK_RETURNS_4H = 180  # 30d closed 4h bars
CORR_SHRINKAGE_WEIGHT = D("0.15")
CORR_SHRINKAGE_TARGET = D("0.85")
CORR_SAME_DIR_FLOOR = D("0.50")
CORR_OPP_DIR_CREDIT_MULT = D("0.50")
CORR_OPP_DIR_CREDIT_CAP = D("0.50")
CORR_DEFAULT_CLUSTER_CAP_R = D("2.0")
CORR_PSD_EIGENVALUE_TOL = D("1e-10")
CORR_SYMMETRY_TOL = D("1e-10")

# Pragmatic L1 Gate thresholds (Contiguous OOS)
L1_MIN_FLOW_COMPLETENESS = D("0.995")
L1_MIN_OPPORTUNITIES_PRAGMATIC = 30
L1_MIN_ACTIVE_QUARTERS = 4
L1_MIN_ACTIVE_SYMBOLS = 3
L1_MIN_ACTIVE_14D_BLOCKS = 12

# N2-HEDGED Stage 0 Funding Persistence Gate constants (VIP0 36 bps RT)
N2H_ENTRY_R24H_MIN_BPS = D("2.5")
N2H_EXIT_R72H_LT_BPS = D("0.5")
N2H_EXIT_NONPOS_CONSEC = 3
N2H_VIP0_RT_BPS = D("36")
N2H_MIN_EPISODES_GE_8D = 12
N2H_MIN_DURATION_DAYS = D("8")
N2H_MIN_MEDIAN_CARRY_BPS = D("72")

DEFAULT_DEV_SQLITE_PATH = Path("/root/.quant-research-data/dev_research.sqlite")

# Base all-taker costs: 5 bps taker fee + 1.5 bps slip = 6.5 bps/side (13 bps RT).
# Maker fee 2 bps used ONLY when resting Maker partial TP fires in Trial #2 exit.
FLOW_TREND_BASE_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("1.5"),
    exit_slippage_bps=D("1.5"),
    entry_liquidity="TAKER",
    target_liquidity="MAKER",
    exit_liquidity="TAKER",
)

FLOW_TREND_TIER3_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("4.0"),
    exit_slippage_bps=D("4.0"),
    entry_liquidity="TAKER",
    target_liquidity="MAKER",
    exit_liquidity="TAKER",
)

_ZERO_SHA256 = "0" * 64
_ROUTER_V3_STAGE2A = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)


# ---------------------------------------------------------------------------
# Partitioning: SWING_MACRO_CONTIGUOUS
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SwingMacroContiguousPlan:
    """Outer-wall-only purge partition plan for multi-week (max_hold > 120h) trends."""

    dev_outer_window: Window
    dev_entry_window: Window
    oos_outer_window: Window
    oos_entry_window: Window
    quarters: tuple[tuple[str, Window], ...]
    purge_ms: int = OUTER_PURGE_MS
    block_width_ms: int = BLOCK_WIDTH_MS

    def assign_quarter(self, time_ms: int) -> str | None:
        timestamp(time_ms)
        for label, window in self.quarters:
            if window.contains(time_ms):
                return label
        return None

    def assign_block_index(self, time_ms: int, *, partition: str) -> int:
        timestamp(time_ms)
        anchor = (
            self.oos_entry_window.start_ms
            if partition == "OOS"
            else self.dev_entry_window.start_ms
        )
        if time_ms < anchor:
            raise ResearchError(f"Timestamp {time_ms} precedes {partition} entry anchor {anchor}")
        return (time_ms - anchor) // self.block_width_ms

    def entry_window(self, partition: str) -> Window:
        if partition == "OOS":
            return self.oos_entry_window
        if partition == "DEV":
            return self.dev_entry_window
        raise ResearchError(f"Unsupported SWING_MACRO_CONTIGUOUS partition: {partition}")

    def outer_window(self, partition: str) -> Window:
        if partition == "OOS":
            return self.oos_outer_window
        if partition == "DEV":
            return self.dev_outer_window
        raise ResearchError(f"Unsupported SWING_MACRO_CONTIGUOUS partition: {partition}")

    def total_oos_blocks(self) -> int:
        span = self.oos_entry_window.end_ms - self.oos_entry_window.start_ms
        return (span + self.block_width_ms - 1) // self.block_width_ms


def swing_macro_contiguous_plan(
    *, max_hold_ms: int = MAX_HOLD_MS
) -> SwingMacroContiguousPlan:
    """Build canonical ``SWING_MACRO_CONTIGUOUS`` windows with ``max_hold_ms`` outer-wall purge."""
    if type(max_hold_ms) is not int or max_hold_ms <= 0:
        raise ResearchError("max_hold_ms must be a positive integer")
    dev_outer = Window(DEV_START_MS, OOS_RAW_START_MS)
    dev_entry = Window(DEV_START_MS, OOS_RAW_START_MS - max_hold_ms)
    oos_outer = Window(OOS_RAW_START_MS, HOLDOUT_START_MS)
    oos_entry = Window(OOS_RAW_START_MS + max_hold_ms, HOLDOUT_START_MS - max_hold_ms)
    quarters = tuple(
        (label, Window(utc_ms(start_iso), utc_ms(end_iso)))
        for label, start_iso, end_iso in QUARTER_BOUNDARIES_ISO
    )
    return SwingMacroContiguousPlan(
        dev_outer_window=dev_outer,
        dev_entry_window=dev_entry,
        oos_outer_window=oos_outer,
        oos_entry_window=oos_entry,
        quarters=quarters,
        purge_ms=max_hold_ms,
        block_width_ms=BLOCK_WIDTH_MS,
    )


def verify_swing_macro_entry_boundary(
    entry_ms: int,
    *,
    partition: str,
    max_hold_ms: int = MAX_HOLD_MS,
    plan: SwingMacroContiguousPlan | None = None,
) -> bool:
    """Verify strict outer-wall purge: ``entry_ms`` in entry window & ``entry_ms + max_hold_ms <= outer.end_ms``."""
    active_plan = plan or swing_macro_contiguous_plan(max_hold_ms=max_hold_ms)
    entry_win = active_plan.entry_window(partition)
    outer_win = active_plan.outer_window(partition)
    if entry_ms + max_hold_ms > HOLDOUT_START_MS:
        return False
    return entry_win.contains(entry_ms) and (entry_ms + max_hold_ms <= outer_win.end_ms)


# ---------------------------------------------------------------------------
# Strategy Config & Spec
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlowVolTrendConfig:
    """Locked parameters for ``FLOW_VOL_TREND_V1`` and switchable exit variants."""

    ema_period_4h: int = EMA_PERIOD_4H
    atr_period_4h: int = ATR_PERIOD_4H
    expansion_atr_mult: Decimal = EXPANSION_ATR_MULT
    tbi_lookback_bars_4h: int = TBI_LOOKBACK_BARS_4H
    tbi_threshold: Decimal = TBI_THRESHOLD
    vol_median_lookback_bars_4h: int = VOL_MEDIAN_LOOKBACK_BARS_4H
    vol_surge_mult: Decimal = VOL_SURGE_MULT
    stop_atr_mult: Decimal = STOP_ATR_MULT
    stop_corridor_min_bps: Decimal = STOP_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = STOP_CORRIDOR_MAX_BPS
    chandelier_activate_mfe_r: Decimal = CHANDELIER_ACTIVATE_MFE_R
    chandelier_atr_mult: Decimal = CHANDELIER_ATR_MULT
    max_hold_hours: int = MAX_HOLD_HOURS
    enable_flow_filter: bool = True
    exit_mode: str = EXIT_MODE_SIMPLE_CHANDELIER
    veto_barrier_lt_0_8r: bool = False
    indicator_window_4h: int = BARRIER_LOOKBACK_4H
    barrier_window_1d: int = BARRIER_LOOKBACK_1D

    def __post_init__(self) -> None:
        if self.exit_mode not in VALID_EXIT_MODES:
            raise ResearchError(f"Unsupported exit_mode: {self.exit_mode!r}")
        if self.exit_mode == EXIT_MODE_SIMPLE_CHANDELIER and self.veto_barrier_lt_0_8r:
            raise ResearchError(
                "Primary Trial #1 SIMPLE_CHANDELIER_V1 must not enable barrier entry veto"
            )
        if self.indicator_window_4h < WARMUP_V3:
            raise ResearchError("indicator_window_4h must be >= 64 for Router V3")
        if self.barrier_window_1d < 20:
            raise ResearchError("barrier_window_1d must be >= 20")
        if not (ZERO < self.stop_corridor_min_bps < self.stop_corridor_max_bps):
            raise ResearchError("Invalid stop corridor bps bounds")
        if self.max_hold_hours <= 0:
            raise ResearchError("max_hold_hours must be positive")

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR


def build_flow_vol_trend_spec(config: FlowVolTrendConfig | None = None) -> StrategySpec:
    """Build canonical immutable ``StrategySpec`` for ``FLOW_VOL_TREND_V1`` or its control."""
    cfg = config or FlowVolTrendConfig()
    strategy_id = FLOW_TREND_STRATEGY_ID if cfg.enable_flow_filter else FLOW_TREND_CONTROL_ID
    factors = (
        ("VOL_EXPANSION_4H_V1", "TBI_8H_FLOW_V1", "QUOTE_VOL_SURGE_4H_V1")
        if cfg.enable_flow_filter
        else ("VOL_EXPANSION_4H_V1", "QUOTE_VOL_SURGE_4H_V1")
    )
    return StrategySpec(
        strategy_id=strategy_id,
        version=FLOW_TREND_VERSION,
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=factors,
        entry="FLOW_VOL_EXPANSION_4H_V1",
        exit=cfg.exit_mode,
        parameters={
            "ema_period_4h": cfg.ema_period_4h,
            "atr_period_4h": cfg.atr_period_4h,
            "expansion_atr_mult": cfg.expansion_atr_mult,
            "tbi_lookback_bars_4h": cfg.tbi_lookback_bars_4h,
            "tbi_threshold": cfg.tbi_threshold,
            "vol_median_lookback_bars_4h": cfg.vol_median_lookback_bars_4h,
            "vol_surge_mult": cfg.vol_surge_mult,
            "stop_atr_mult": cfg.stop_atr_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "chandelier_activate_mfe_r": cfg.chandelier_activate_mfe_r,
            "chandelier_atr_mult": cfg.chandelier_atr_mult,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_flow_filter": cfg.enable_flow_filter,
            "exit_mode": cfg.exit_mode,
            "veto_barrier_lt_0_8r": cfg.veto_barrier_lt_0_8r,
            "indicator_window_4h": cfg.indicator_window_4h,
            "barrier_window_1d": cfg.barrier_window_1d,
        },
        warmup_bars={
            "1d": max(WARMUP_V3, cfg.barrier_window_1d),
            "4h": cfg.indicator_window_4h,
        },
    )


# ---------------------------------------------------------------------------
# Causal Indicators & Router V3 State F Evaluation
# ---------------------------------------------------------------------------


@exact
def exact_median(values: Sequence[Decimal]) -> Decimal:
    """Exact Decimal median over a non-empty sequence."""
    if not values:
        raise ResearchError("Cannot compute median of empty sequence")
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / D(2)


@exact
def compute_tbi_8h(bars_4h: Sequence[Kline]) -> Decimal:
    """Trailing 8h (2 finalized 4h bars) net taker-buy quote imbalance ``sum_2(tbqv)/sum_2(qv) - 0.50``."""
    if len(bars_4h) < TBI_LOOKBACK_BARS_4H:
        raise ResearchError("Insufficient 4h bars for TBI_8h")
    pair = bars_4h[-TBI_LOOKBACK_BARS_4H:]
    total_qv = ZERO
    total_tbqv = ZERO
    for bar in pair:
        if bar.quote_volume is None or bar.taker_buy_quote_volume is None:
            raise ResearchError("Missing quote_volume or taker_buy_quote_volume")
        if bar.quote_volume < ZERO or bar.taker_buy_quote_volume < ZERO:
            raise ResearchError("Negative volume in TBI_8h")
        if bar.taker_buy_quote_volume > bar.quote_volume:
            raise ResearchError("taker_buy_quote_volume exceeds quote_volume")
        total_qv += bar.quote_volume
        total_tbqv += bar.taker_buy_quote_volume
    if total_qv <= ZERO:
        raise ResearchError("Zero trailing 8h quote volume")
    return total_tbqv / total_qv - D("0.50")


@exact
def compute_volume_surge(
    bars_4h: Sequence[Kline], lookback: int = VOL_MEDIAN_LOOKBACK_BARS_4H
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(current_quote_vol, median_20_quote_vol, surge_ratio)`` on finalized 4h bars."""
    if len(bars_4h) < lookback:
        raise ResearchError("Insufficient 4h bars for volume surge median")
    window = bars_4h[-lookback:]
    qvs: list[Decimal] = []
    for bar in window:
        if bar.quote_volume is None or bar.quote_volume < ZERO:
            raise ResearchError("Missing or invalid quote_volume in volume surge window")
        qvs.append(bar.quote_volume)
    med = exact_median(qvs)
    current = qvs[-1]
    if med <= ZERO:
        raise ResearchError("Zero median quote volume")
    return current, med, current / med


def _check_causal_visibility(bars: Sequence[Kline], decision_ms: int) -> None:
    for bar in bars:
        if bar.available_ms > decision_ms or bar.close_ms > decision_ms:
            raise LookaheadError(
                f"Bar closing at {bar.close_ms} exceeds causal cutoff {decision_ms}"
            )


def _is_contiguous_tail(bars: Sequence[Kline], expected_end_ms: int, width_ms: int) -> bool:
    if not bars or bars[-1].close_ms != expected_end_ms:
        return False
    for idx in range(len(bars) - 1, 0, -1):
        if bars[idx].open_ms != bars[idx - 1].close_ms:
            return False
        if bars[idx].close_ms - bars[idx].open_ms != width_ms:
            return False
    return bars[0].close_ms - bars[0].open_ms == width_ms


def evaluate_router_v3_state(
    symbol: str,
    decision_ms: int,
    bars_1d: Sequence[Kline],
    bars_4h: Sequence[Kline],
) -> RegimeSnapshotV3:
    """Evaluate exact ``quant_research.strategy_lab.regime_router_v3.RegimeRouterV3`` causally at ``decision_ms``."""
    _check_causal_visibility(bars_1d, decision_ms)
    _check_causal_visibility(bars_4h, decision_ms)
    d1_tail = tuple(bars_1d[-WARMUP_V3:]) if len(bars_1d) >= WARMUP_V3 else tuple(bars_1d)
    h4_tail = tuple(bars_4h[-WARMUP_V3:]) if len(bars_4h) >= WARMUP_V3 else tuple(bars_4h)
    eval_input = StrategyEvaluationInput(
        generation_id=_ZERO_SHA256,
        cycle_ms=decision_ms,
        bar_cutoff_ms=decision_ms,
        symbol=symbol,
        evidence_lane="STAGE2A_OFFLINE_RESEARCH",
        source_origin="DEV_RESEARCH_SQLITE",
        source_publication_sha256=_ZERO_SHA256,
        bars={"1d": d1_tail, "4h": h4_tail},
        funding=(),
        oi=(),
        context={},
    )
    return _ROUTER_V3_STAGE2A.route(eval_input)


# ---------------------------------------------------------------------------
# Causal Strong Resistance / Support Barrier Quantification (1D/4H + HVN)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StructuralCluster:
    """Causal multi-touch 1D/4H structural resistance or support cluster."""

    level: Decimal
    touch_count: int
    d1_pivot_count: int
    h4_pivot_count: int


@dataclass(frozen=True, slots=True)
class VolumeProfileNode:
    """Causal trailing OHLC Range-based Volume Profile Proxy High-Volume Node (HVN)."""

    center_price: Decimal
    low_price: Decimal
    high_price: Decimal
    quote_volume: Decimal
    volume_ratio_to_mean: Decimal
    method: str = HVN_METHOD_LABEL


@dataclass(frozen=True, slots=True)
class StrongBarrierAssessment:
    """Causal assessment of strong resistance (LONG) or support (SHORT) ahead of entry.

    HVN confluence uses the ``OHLC Range-based Volume Profile Proxy`` computed from
    trailing finalized 4H bar OHLC ranges and quote volumes (not tick/orderbook L2 volume).
    """

    direction: str
    reference_price: Decimal
    atr_4h: Decimal
    d_stop_price: Decimal
    nearest_barrier_price: Decimal | None
    barrier_distance_r: Decimal | None
    barrier_touch_count: int
    barrier_hvn_volume_ratio: Decimal | None
    proximity_bucket: str
    entry_filter_flag_lt_0_8r: bool
    structural_clusters: tuple[StructuralCluster, ...]
    hvn_nodes: tuple[VolumeProfileNode, ...]
    hvn_method: str = HVN_METHOD_LABEL


@exact
def compute_causal_volume_profile_hvns(
    bars_4h: Sequence[Kline],
    *,
    num_bins: int = BARRIER_VP_BINS,
    hvn_mult: Decimal = BARRIER_HVN_MULT,
) -> tuple[VolumeProfileNode, ...]:
    """Compute causal High-Volume Nodes via OHLC Range-based Volume Profile Proxy over 4h bars."""
    if not bars_4h or num_bins < 4:
        return ()
    min_low = min(bar.low for bar in bars_4h)
    max_high = max(bar.high for bar in bars_4h)
    price_span = max_high - min_low
    if price_span <= ZERO:
        return ()
    bin_width = price_span / D(num_bins)
    vols = [ZERO for _ in range(num_bins)]
    for bar in bars_4h:
        qvol = (
            bar.quote_volume
            if bar.quote_volume is not None and bar.quote_volume > ZERO
            else bar.volume * (bar.high + bar.low + bar.close) / D(3)
        )
        if qvol <= ZERO:
            continue
        lo_idx = int((bar.low - min_low) / bin_width)
        hi_idx = int((bar.high - min_low) / bin_width)
        lo_idx = max(0, min(num_bins - 1, lo_idx))
        hi_idx = max(0, min(num_bins - 1, hi_idx))
        span_bins = hi_idx - lo_idx + 1
        share = qvol / D(span_bins)
        for idx in range(lo_idx, hi_idx + 1):
            vols[idx] += share

    mean_vol = sum(vols, ZERO) / D(num_bins)
    if mean_vol <= ZERO:
        return ()

    hvns: list[VolumeProfileNode] = []
    for idx, vol in enumerate(vols):
        ratio = vol / mean_vol
        left_ok = idx == 0 or vol >= vols[idx - 1]
        right_ok = idx == num_bins - 1 or vol >= vols[idx + 1]
        if ratio >= hvn_mult and left_ok and right_ok:
            lo_p = min_low + D(idx) * bin_width
            hi_p = lo_p + bin_width
            hvns.append(
                VolumeProfileNode(
                    center_price=(lo_p + hi_p) / D(2),
                    low_price=lo_p,
                    high_price=hi_p,
                    quote_volume=vol,
                    volume_ratio_to_mean=ratio,
                )
            )
    return tuple(hvns)


@exact
def detect_strong_barrier(
    bars_1d: Sequence[Kline],
    bars_4h: Sequence[Kline],
    *,
    direction: str,
    reference_price: Decimal,
    atr_4h: Decimal,
    d_stop_price: Decimal,
    decision_ms: int,
    lookback_4h: int = BARRIER_LOOKBACK_4H,
    lookback_1d: int = BARRIER_LOOKBACK_1D,
) -> StrongBarrierAssessment:
    """Quantify causal strong resistance/support via 1D/4H clusters + OHLC Range-based Volume Profile Proxy."""
    if direction not in {"LONG", "SHORT"}:
        raise ResearchError(f"Invalid direction: {direction!r}")
    if reference_price <= ZERO or atr_4h <= ZERO or d_stop_price <= ZERO:
        raise ResearchError("reference_price, atr_4h, and d_stop_price must be positive")
    _check_causal_visibility(bars_1d, decision_ms)
    _check_causal_visibility(bars_4h, decision_ms)

    sign = 1 if direction == "LONG" else -1
    h4_win = tuple(bars_4h[-lookback_4h:])
    d1_win = tuple(bars_1d[-lookback_1d:])

    # Confirmed causal fractal pivots (lag=2 guarantees confirmation strictly <= decision_ms).
    # Include same-side structural extremes AND polarity-flip extremes strictly ahead of price.
    raw_levels: list[tuple[Decimal, str]] = []
    for frame_tag, seq in (("1d", d1_win), ("4h", h4_win)):
        if len(seq) < 2 * BARRIER_PIVOT_LAG + 1:
            continue
        for highs_flag in (True, False):
            for level, confirmed_ms in pivots(seq, highs=highs_flag, lag=BARRIER_PIVOT_LAG):
                if confirmed_ms <= decision_ms and sign * (level - reference_price) > ZERO:
                    raw_levels.append((level, frame_tag))

    # Cluster nearby pivot levels within BARRIER_CLUSTER_TOL_ATR * atr_4h.
    cluster_tol = BARRIER_CLUSTER_TOL_ATR * atr_4h
    touch_band = BARRIER_TOUCH_BAND_ATR * atr_4h
    raw_levels.sort(key=lambda item: item[0])
    groups: list[list[tuple[Decimal, str]]] = []
    for lvl, tag in raw_levels:
        if not groups:
            groups.append([(lvl, tag)])
            continue
        group_avg = sum((x[0] for x in groups[-1]), ZERO) / D(len(groups[-1]))
        if abs(lvl - group_avg) <= cluster_tol:
            groups[-1].append((lvl, tag))
        else:
            groups.append([(lvl, tag)])

    clusters: list[StructuralCluster] = []
    for grp in groups:
        d1_cnt = sum(1 for _, tag in grp if tag == "1d")
        h4_cnt = sum(1 for _, tag in grp if tag == "4h")
        # Weight 1D pivots 2x and 4H pivots 1x for centroid precision.
        weighted_sum = sum(
            (lvl * (D(2) if tag == "1d" else D(1)) for lvl, tag in grp), ZERO
        )
        weight_tot = D(2 * d1_cnt + h4_cnt)
        center = weighted_sum / weight_tot
        # Count distinct causal touches (pivots + trailing 1D rejections into the zone).
        d1_bar_touches = sum(
            1
            for bar in d1_win
            if (
                direction == "LONG"
                and abs(bar.high - center) <= touch_band
                and bar.close <= center + touch_band
            )
            or (
                direction == "SHORT"
                and abs(bar.low - center) <= touch_band
                and bar.close >= center - touch_band
            )
        )
        touch_count = max(d1_cnt + h4_cnt, d1_bar_touches)
        if touch_count >= BARRIER_MIN_TOUCHES and sign * (center - reference_price) > ZERO:
            clusters.append(
                StructuralCluster(
                    level=center,
                    touch_count=touch_count,
                    d1_pivot_count=d1_cnt,
                    h4_pivot_count=h4_cnt,
                )
            )

    hvns = compute_causal_volume_profile_hvns(h4_win)
    confluence_tol = BARRIER_CONFLUENCE_ATR * atr_4h

    # Confluent strong barriers: multi-touch structural cluster aligned with an HVN.
    confluent: list[tuple[Decimal, StructuralCluster, VolumeProfileNode]] = []
    for cluster in clusters:
        best_hvn: VolumeProfileNode | None = None
        for node in hvns:
            if abs(cluster.level - node.center_price) <= confluence_tol:
                if best_hvn is None or node.volume_ratio_to_mean > best_hvn.volume_ratio_to_mean:
                    best_hvn = node
        if best_hvn is not None:
            dist_r = sign * (cluster.level - reference_price) / d_stop_price
            if dist_r > ZERO:
                confluent.append((dist_r, cluster, best_hvn))

    if not confluent:
        return StrongBarrierAssessment(
            direction=direction,
            reference_price=reference_price,
            atr_4h=atr_4h,
            d_stop_price=d_stop_price,
            nearest_barrier_price=None,
            barrier_distance_r=None,
            barrier_touch_count=0,
            barrier_hvn_volume_ratio=None,
            proximity_bucket="PRICE_DISCOVERY",
            entry_filter_flag_lt_0_8r=False,
            structural_clusters=tuple(clusters),
            hvn_nodes=hvns,
        )

    confluent.sort(key=lambda item: item[0])
    dist_r, nearest_cluster, nearest_hvn = confluent[0]
    if dist_r < BARRIER_WARN_LT_R:
        bucket = "LT_0_8R"
    elif dist_r < BARRIER_PARTIAL_MIN_R:
        bucket = "BETWEEN_0_8R_1_0R"
    elif dist_r <= BARRIER_PARTIAL_MAX_R:
        bucket = "BAND_1_0R_1_8R"
    else:
        bucket = "GT_1_8R"

    return StrongBarrierAssessment(
        direction=direction,
        reference_price=reference_price,
        atr_4h=atr_4h,
        d_stop_price=d_stop_price,
        nearest_barrier_price=nearest_cluster.level,
        barrier_distance_r=dist_r,
        barrier_touch_count=nearest_cluster.touch_count,
        barrier_hvn_volume_ratio=nearest_hvn.volume_ratio_to_mean,
        proximity_bucket=bucket,
        entry_filter_flag_lt_0_8r=dist_r < BARRIER_WARN_LT_R,
        structural_clusters=tuple(clusters),
        hvn_nodes=hvns,
    )


# ---------------------------------------------------------------------------
# Entry Signal Evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlowVolSignalEvaluation:
    """Deterministic causal evaluation record at a finalized 4h close."""

    symbol: str
    decision_ms: int
    eligible: bool
    direction: str | None
    reasons: tuple[str, ...]
    router_v3_state: str
    close_4h: Decimal | None = None
    ema_20_4h: Decimal | None = None
    atr_14_4h: Decimal | None = None
    tbi_8h: Decimal | None = None
    quote_vol_4h: Decimal | None = None
    vol_median_20_4h: Decimal | None = None
    vol_surge_ratio: Decimal | None = None
    d_stop_price: Decimal | None = None
    d_stop_bps: Decimal | None = None
    passed_core_rules_before_corridor: bool = False
    passed_stop_corridor: bool = False
    barrier: StrongBarrierAssessment | None = None


@exact
def evaluate_flow_vol_trend_signal(
    market: MarketSlice,
    *,
    config: FlowVolTrendConfig | None = None,
    enable_flow_filter: bool | None = None,
    compute_barrier: bool = True,
) -> FlowVolSignalEvaluation:
    """Evaluate the 4 locked ``FLOW_VOL_TREND_V1`` rules causally on a ``MarketSlice``."""
    cfg = config or FlowVolTrendConfig()
    use_flow = cfg.enable_flow_filter if enable_flow_filter is None else enable_flow_filter
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_4H != 0:
        return FlowVolSignalEvaluation(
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

    min_4h = max(WARMUP_V3, cfg.ema_period_4h, cfg.atr_period_4h + 1, cfg.vol_median_lookback_bars_4h)
    if len(bars_4h) < min_4h or len(bars_1d) < WARMUP_V3:
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )

    h4_eval = bars_4h[-cfg.indicator_window_4h :] if len(bars_4h) > cfg.indicator_window_4h else bars_4h
    if not _is_contiguous_tail(h4_eval[-WARMUP_V3:], decision_ms, WIDTH_4H):
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_CONTIGUOUS_4H_TAIL",),
            router_v3_state=RegimeStateV3.UNKNOWN.value,
        )

    # Rule 1: Volatility expansion on finalized 4h close
    closes_4h = tuple(bar.close for bar in h4_eval)
    ema_20 = ema(closes_4h, cfg.ema_period_4h)[-1]
    atr_14 = atr_series(h4_eval, cfg.atr_period_4h)[-1]
    close_4h = h4_eval[-1].close
    if atr_14 <= ZERO:
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state="NOT_EVALUATED",
            close_4h=close_4h,
            ema_20_4h=ema_20,
            atr_14_4h=atr_14,
        )

    upper_band = ema_20 + cfg.expansion_atr_mult * atr_14
    lower_band = ema_20 - cfg.expansion_atr_mult * atr_14
    if close_4h > upper_band:
        direction = "LONG"
    elif close_4h < lower_band:
        direction = "SHORT"
    else:
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_VOL_EXPANSION",),
            router_v3_state="NOT_EVALUATED",
            close_4h=close_4h,
            ema_20_4h=ema_20,
            atr_14_4h=atr_14,
        )

    # Rule 3: Volume surge (evaluated early; fail-closed if quote_volume missing)
    try:
        qvol_4h, vol_med_20, surge_ratio = compute_volume_surge(
            h4_eval, lookback=cfg.vol_median_lookback_bars_4h
        )
    except ResearchError:
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("MISSING_OR_INVALID_QUOTE_VOLUME",),
            router_v3_state="NOT_EVALUATED",
            close_4h=close_4h,
            ema_20_4h=ema_20,
            atr_14_4h=atr_14,
        )

    # Rule 2: Independent trailing 8h taker-buy imbalance (always computed for telemetry;
    # gated only when use_flow=True)
    tbi_8h: Decimal | None = None
    tbi_error: str | None = None
    try:
        tbi_8h = compute_tbi_8h(h4_eval)
    except ResearchError:
        tbi_error = "MISSING_OR_INVALID_TBI_8H"

    if use_flow and tbi_error is not None:
        return FlowVolSignalEvaluation(
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=(tbi_error,),
            router_v3_state="NOT_EVALUATED",
            close_4h=close_4h,
            ema_20_4h=ema_20,
            atr_14_4h=atr_14,
            quote_vol_4h=qvol_4h,
            vol_median_20_4h=vol_med_20,
            vol_surge_ratio=surge_ratio,
        )

    reasons: list[str] = []
    if surge_ratio < cfg.vol_surge_mult:
        reasons.append("VOLUME_SURGE_NOT_MET")

    if use_flow:
        assert tbi_8h is not None
        if direction == "LONG" and tbi_8h < cfg.tbi_threshold:
            reasons.append("TBI_8H_BELOW_LONG_THRESHOLD")
        elif direction == "SHORT" and tbi_8h > -cfg.tbi_threshold:
            reasons.append("TBI_8H_ABOVE_SHORT_THRESHOLD")

    # Rule 4: Router V3 State F (SHOCK_DISLOCATION) exclusion ONLY
    v3_snap = evaluate_router_v3_state(market.symbol, decision_ms, bars_1d, h4_eval)
    if v3_snap.state == RegimeStateV3.SHOCK_DISLOCATION:
        reasons.append("ROUTER_V3_STATE_F_SHOCK_DISLOCATION")
    elif v3_snap.state in {RegimeStateV3.INSUFFICIENT_WARMUP, RegimeStateV3.UNKNOWN}:
        reasons.append(f"ROUTER_V3_{v3_snap.state.value}")

    passed_core = len(reasons) == 0

    # Stop corridor gate: d_stop = 2.5 * ATR_14(4h) in [260 bps, 800 bps]
    d_stop_price = cfg.stop_atr_mult * atr_14
    d_stop_bps = (d_stop_price / close_4h) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= d_stop_bps <= cfg.stop_corridor_max_bps
    if not passed_corridor:
        if d_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    barrier: StrongBarrierAssessment | None = None
    if compute_barrier and passed_core and passed_corridor:
        barrier = detect_strong_barrier(
            bars_1d,
            h4_eval,
            direction=direction,
            reference_price=close_4h,
            atr_4h=atr_14,
            d_stop_price=d_stop_price,
            decision_ms=decision_ms,
            lookback_4h=cfg.indicator_window_4h,
            lookback_1d=cfg.barrier_window_1d,
        )
        if cfg.veto_barrier_lt_0_8r and barrier.entry_filter_flag_lt_0_8r:
            reasons.append("STRONG_BARRIER_VETO_LT_0_8R")

    return FlowVolSignalEvaluation(
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_4h=close_4h,
        ema_20_4h=ema_20,
        atr_14_4h=atr_14,
        tbi_8h=tbi_8h,
        quote_vol_4h=qvol_4h,
        vol_median_20_4h=vol_med_20,
        vol_surge_ratio=surge_ratio,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=passed_core,
        passed_stop_corridor=passed_corridor,
        barrier=barrier,
    )


# ---------------------------------------------------------------------------
# Switchable Exit Modules: SimpleChandelierV1Exit vs StrongResistanceFrontRunExit
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlowExitInitialPlan:
    """Resolved initial exit geometry produced by an exit module at entry."""

    exit_mode: str
    initial_stop_price: Decimal
    risk_per_base: Decimal
    max_hold_ms: int
    chandelier_activate_mfe_r: Decimal
    chandelier_atr_mult: Decimal
    partial_tp_price: Decimal | None = None
    partial_tp_fraction: Decimal = ZERO
    breakeven_after_partial: bool = False
    barrier_bucket: str = "NOT_USED"
    entry_filter_flag_lt_0_8r: bool = False


class SimpleChandelierV1Exit:
    """Primary Trial #1 exit: 0% fixed TP, zero BE < 1.50R, monotonic 3.0*ATR_4h Chandelier."""

    module_id: str = EXIT_MODE_SIMPLE_CHANDELIER

    def __init__(
        self,
        *,
        activate_mfe_r: Decimal = CHANDELIER_ACTIVATE_MFE_R,
        chandelier_atr_mult: Decimal = CHANDELIER_ATR_MULT,
        max_hold_ms: int = MAX_HOLD_MS,
        tick: Decimal = DEFAULT_INSTRUMENT.tick,
    ) -> None:
        self.activate_mfe_r = activate_mfe_r
        self.chandelier_atr_mult = chandelier_atr_mult
        self.max_hold_ms = max_hold_ms
        self.tick = tick

    @exact
    def build_plan(
        self,
        *,
        direction: str,
        entry_price: Decimal,
        d_stop_price: Decimal,
        atr_4h: Decimal,
        barrier: StrongBarrierAssessment | None = None,
    ) -> FlowExitInitialPlan:
        del atr_4h, barrier  # Primary Trial #1 ignores resistance barriers completely.
        sign = 1 if direction == "LONG" else -1
        raw_stop = entry_price - sign * d_stop_price
        stop_price = round_grid(raw_stop, self.tick, up=(sign < 0))
        risk = sign * (entry_price - stop_price)
        if stop_price <= ZERO or risk <= ZERO:
            raise ResearchError("Invalid initial stop geometry")
        return FlowExitInitialPlan(
            exit_mode=self.module_id,
            initial_stop_price=stop_price,
            risk_per_base=risk,
            max_hold_ms=self.max_hold_ms,
            chandelier_activate_mfe_r=self.activate_mfe_r,
            chandelier_atr_mult=self.chandelier_atr_mult,
            partial_tp_price=None,
            partial_tp_fraction=ZERO,
            breakeven_after_partial=False,
            barrier_bucket="NOT_USED",
            entry_filter_flag_lt_0_8r=False,
        )

    @exact
    def update_trail_stop(
        self,
        *,
        direction: str,
        current_stop: Decimal,
        watermark: Decimal,
        atr_4h_closed: Decimal,
        mfe_r: Decimal,
        trail_active: bool,
    ) -> tuple[Decimal, bool]:
        """Monotonic 4H Chandelier update evaluated strictly on finalized 4h closes."""
        sign = 1 if direction == "LONG" else -1
        active = trail_active or (mfe_r >= self.activate_mfe_r)
        if not active:
            return current_stop, False
        raw_candidate = watermark - sign * self.chandelier_atr_mult * atr_4h_closed
        # Tick-round away from entry (conservative: floor for LONG, ceil for SHORT).
        candidate = round_grid(raw_candidate, self.tick, up=(sign < 0))
        if sign > 0:
            return max(current_stop, candidate), True
        return min(current_stop, candidate), True


class StrongResistanceFrontRunExit:
    """Switchable Trial #2 A/B exit: 55% Maker front-run partial TP at [1.0R, 1.8R] barriers.

    Strictly separate from Primary Trial #1:
    - Flags strong barriers ``< 0.8R`` ahead as an entry-filter diagnostic.
    - When a causal strong barrier sits in ``[1.0R, 1.8R]`` ahead:
      places a resting Maker partial TP (``55%``, front-run by ``0.25 * ATR_4h``,
      strict trade-through ``>= max(tick, 1bp)``), and after partial fill moves
      remaining ``45%`` to breakeven + ``SIMPLE_CHANDELIER_V1``.
    - When no strong barrier sits ahead (price discovery) or barrier is outside
      ``[1.0R, 1.8R]``, runs ``100%`` ``SIMPLE_CHANDELIER_V1``.
    """

    module_id: str = EXIT_MODE_STRONG_RESISTANCE

    def __init__(
        self,
        *,
        partial_fraction: Decimal = BARRIER_PARTIAL_FRACTION,
        front_run_atr_mult: Decimal = BARRIER_FRONT_RUN_ATR,
        band_min_r: Decimal = BARRIER_PARTIAL_MIN_R,
        band_max_r: Decimal = BARRIER_PARTIAL_MAX_R,
        activate_mfe_r: Decimal = CHANDELIER_ACTIVATE_MFE_R,
        chandelier_atr_mult: Decimal = CHANDELIER_ATR_MULT,
        max_hold_ms: int = MAX_HOLD_MS,
        tick: Decimal = DEFAULT_INSTRUMENT.tick,
    ) -> None:
        self.partial_fraction = partial_fraction
        self.front_run_atr_mult = front_run_atr_mult
        self.band_min_r = band_min_r
        self.band_max_r = band_max_r
        self.tick = tick
        self._chandelier = SimpleChandelierV1Exit(
            activate_mfe_r=activate_mfe_r,
            chandelier_atr_mult=chandelier_atr_mult,
            max_hold_ms=max_hold_ms,
            tick=tick,
        )

    @exact
    def build_plan(
        self,
        *,
        direction: str,
        entry_price: Decimal,
        d_stop_price: Decimal,
        atr_4h: Decimal,
        barrier: StrongBarrierAssessment | None = None,
    ) -> FlowExitInitialPlan:
        base = self._chandelier.build_plan(
            direction=direction,
            entry_price=entry_price,
            d_stop_price=d_stop_price,
            atr_4h=atr_4h,
            barrier=None,
        )
        if barrier is None:
            return FlowExitInitialPlan(
                exit_mode=self.module_id,
                initial_stop_price=base.initial_stop_price,
                risk_per_base=base.risk_per_base,
                max_hold_ms=base.max_hold_ms,
                chandelier_activate_mfe_r=base.chandelier_activate_mfe_r,
                chandelier_atr_mult=base.chandelier_atr_mult,
                partial_tp_price=None,
                partial_tp_fraction=ZERO,
                breakeven_after_partial=False,
                barrier_bucket="PRICE_DISCOVERY",
                entry_filter_flag_lt_0_8r=False,
            )

        sign = 1 if direction == "LONG" else -1
        partial_price: Decimal | None = None
        partial_frac = ZERO
        be_after_partial = False

        if (
            barrier.nearest_barrier_price is not None
            and barrier.barrier_distance_r is not None
            and self.band_min_r <= barrier.barrier_distance_r <= self.band_max_r
        ):
            raw_tp = barrier.nearest_barrier_price - sign * self.front_run_atr_mult * atr_4h
            # Round front-run TP conservatively inside the barrier (toward entry).
            candidate_tp = round_grid(raw_tp, self.tick, up=(sign < 0))
            if sign * (candidate_tp - entry_price) > ZERO:
                partial_price = candidate_tp
                partial_frac = self.partial_fraction
                be_after_partial = True

        return FlowExitInitialPlan(
            exit_mode=self.module_id,
            initial_stop_price=base.initial_stop_price,
            risk_per_base=base.risk_per_base,
            max_hold_ms=base.max_hold_ms,
            chandelier_activate_mfe_r=base.chandelier_activate_mfe_r,
            chandelier_atr_mult=base.chandelier_atr_mult,
            partial_tp_price=partial_price,
            partial_tp_fraction=partial_frac,
            breakeven_after_partial=be_after_partial,
            barrier_bucket=barrier.proximity_bucket,
            entry_filter_flag_lt_0_8r=barrier.entry_filter_flag_lt_0_8r,
        )

    @exact
    def maker_partial_filled(self, *, direction: str, tp_price: Decimal, bar_5m: Kline) -> bool:
        """Strict Maker trade-through fill check: ``>= max(tick, 1bp)`` beyond resting price."""
        trade_through = max(self.tick, tp_price * MAKER_TRADE_THROUGH_MIN_BPS / BPS)
        if direction == "LONG":
            return bar_5m.high >= tp_price + trade_through
        return bar_5m.low <= tp_price - trade_through

    @exact
    def update_trail_stop(
        self,
        *,
        direction: str,
        current_stop: Decimal,
        watermark: Decimal,
        atr_4h_closed: Decimal,
        mfe_r: Decimal,
        trail_active: bool,
    ) -> tuple[Decimal, bool]:
        return self._chandelier.update_trail_stop(
            direction=direction,
            current_stop=current_stop,
            watermark=watermark,
            atr_4h_closed=atr_4h_closed,
            mfe_r=mfe_r,
            trail_active=trail_active,
        )


def build_exit_module(
    config: FlowVolTrendConfig, *, tick: Decimal = DEFAULT_INSTRUMENT.tick
) -> SimpleChandelierV1Exit | StrongResistanceFrontRunExit:
    """Factory returning the configured switchable exit module."""
    if config.exit_mode == EXIT_MODE_SIMPLE_CHANDELIER:
        return SimpleChandelierV1Exit(
            activate_mfe_r=config.chandelier_activate_mfe_r,
            chandelier_atr_mult=config.chandelier_atr_mult,
            max_hold_ms=config.max_hold_ms,
            tick=tick,
        )
    if config.exit_mode == EXIT_MODE_STRONG_RESISTANCE:
        return StrongResistanceFrontRunExit(
            activate_mfe_r=config.chandelier_activate_mfe_r,
            chandelier_atr_mult=config.chandelier_atr_mult,
            max_hold_ms=config.max_hold_ms,
            tick=tick,
        )
    raise ResearchError(f"Unsupported exit_mode: {config.exit_mode!r}")


# ---------------------------------------------------------------------------
# Pure-Stdlib Single-Symbol Replay Simulator (Synthetic-Verified Only Here)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SimulatedFlowTrade:
    """Completed unthrottled ``1.0R`` trade record from ``FlowVolTrendSimulator``."""

    symbol: str
    direction: str
    exit_mode: str
    decision_ms: int
    entry_ms: int
    exit_ms: int
    entry_price: Decimal
    initial_stop_price: Decimal
    final_stop_price: Decimal
    risk_per_base: Decimal
    initial_quantity: Decimal
    fills: tuple[Fill, ...]
    funding: tuple[FundingCashflow, ...]
    exit_reason: str
    partial_tp_filled: bool
    chandelier_activated: bool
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
    barrier_bucket: str
    entry_filter_flag_lt_0_8r: bool


@dataclass(frozen=True, slots=True)
class FlowSimulationResult:
    """Result bundle from synthetic ``FlowVolTrendSimulator`` execution."""

    symbol: str
    partition: str
    exit_mode: str
    trades: tuple[SimulatedFlowTrade, ...]
    window_end_exits: int
    boundary_violations: int
    signals_evaluated: int
    signals_eligible: int


class FlowVolTrendSimulator:
    """Self-contained causal single-symbol replay simulator for ``FLOW_VOL_TREND_V1``.

    Enforces:
    - ``NEXT_BAR_OPEN`` with ``+5m`` delay (``entry_delay_bars = 1``).
    - ``CONSERVATIVE_STOP_FIRST`` bar order:
      ``NEXT_OPEN_GAP_STOP -> PENDING_NEXT_OPEN_EXIT -> INTERIOR_FUNDING ->
      INTRABAR_STOP_FIRST -> RESTING_MAKER_TP (strict >= max(tick, 1bp), never on entry bar) ->
      CLOSED_BAR_TRAIL_UPDATE (effective next bar) -> BOUNDARY_FUNDING -> TIME_EXIT``.
    - ``SWING_MACRO_CONTIGUOUS`` outer-wall purge (``WINDOW_END = 0``).
    - Strict unthrottled ``1.0R`` unit evaluation (anti-laundering invariant).
    """

    def __init__(
        self,
        *,
        config: FlowVolTrendConfig | None = None,
        cost: CostModel = FLOW_TREND_BASE_COSTS,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        unit_risk_usdt: Decimal = D("100"),
    ) -> None:
        self.config = config or FlowVolTrendConfig()
        self.cost = cost
        self.instrument = instrument
        self.unit_risk_usdt = unit_risk_usdt
        self.exit_module = build_exit_module(self.config, tick=instrument.tick)

    @exact
    def run(
        self,
        tape: MarketTape,
        *,
        entry_window: Window,
        outer_window: Window,
    ) -> FlowSimulationResult:
        """Simulate on a ``MarketTape`` strictly inside ``entry_window`` / ``outer_window``."""
        if entry_window.end_ms + self.config.max_hold_ms > outer_window.end_ms:
            raise ResearchError(
                "entry_window.end_ms + max_hold_ms exceeds outer_window.end_ms (purge violation)"
            )

        bars_5m = tape.bars.get("5m", ())
        bars_4h = tape.bars.get("4h", ())
        bars_1d = tape.bars.get("1d", ())
        if not bars_5m or not bars_4h:
            raise SimulationDataGap("Missing 5m or 4h bars on tape")

        # Index 5m bars by open_ms for exact O(1) lookup and gap detection.
        m5_by_open: dict[int, Kline] = {bar.open_ms: bar for bar in bars_5m}
        h4_by_close: dict[int, int] = {bar.close_ms: idx for idx, bar in enumerate(bars_4h)}
        d1_closes = [bar.close_ms for bar in bars_1d]
        funding_by_ms: dict[int, Funding] = {f.funding_time_ms: f for f in tape.funding}

        trades: list[SimulatedFlowTrade] = []
        signals_evaluated = 0
        signals_eligible = 0
        window_end_exits = 0
        boundary_violations = 0
        busy_until_ms = 0

        for h4_idx, h4_bar in enumerate(bars_4h):
            decision_ms = h4_bar.close_ms
            if decision_ms < entry_window.start_ms:
                continue
            if decision_ms >= entry_window.end_ms:
                break
            if decision_ms < busy_until_ms:
                continue

            d1_end = bisect_right(d1_closes, decision_ms)
            slice_bars = {
                "4h": bars_4h[max(0, h4_idx + 1 - self.config.indicator_window_4h) : h4_idx + 1],
                "1d": bars_1d[max(0, d1_end - max(WARMUP_V3, self.config.barrier_window_1d)) : d1_end],
            }
            market = MarketSlice(tape.symbol, decision_ms, slice_bars)
            signals_evaluated += 1
            ev = evaluate_flow_vol_trend_signal(
                market,
                config=self.config,
                compute_barrier=(self.config.exit_mode == EXIT_MODE_STRONG_RESISTANCE),
            )
            if not ev.eligible or ev.direction is None or ev.d_stop_price is None or ev.atr_14_4h is None:
                continue
            signals_eligible += 1

            # +5m delayed open fill (NEXT_BAR_OPEN, entry_delay_bars=1)
            entry_bar_open_ms = decision_ms + WIDTH_5M
            entry_bar = m5_by_open.get(entry_bar_open_ms)
            if entry_bar is None:
                raise SimulationDataGap(
                    f"Missing +5m entry bar at {entry_bar_open_ms} for {tape.symbol}"
                )
            if entry_bar_open_ms + self.config.max_hold_ms > outer_window.end_ms:
                boundary_violations += 1
                continue

            trade = self._simulate_single_trade(
                symbol=tape.symbol,
                decision_ms=decision_ms,
                entry_bar=entry_bar,
                direction=ev.direction,
                d_stop_price=ev.d_stop_price,
                atr_4h_entry=ev.atr_14_4h,
                barrier=ev.barrier,
                m5_by_open=m5_by_open,
                bars_4h=bars_4h,
                h4_by_close=h4_by_close,
                funding_by_ms=funding_by_ms,
                outer_end_ms=outer_window.end_ms,
            )
            if trade.exit_reason == "WINDOW_END":
                window_end_exits += 1
            trades.append(trade)
            busy_until_ms = trade.exit_ms

        return FlowSimulationResult(
            symbol=tape.symbol,
            partition="CUSTOM",
            exit_mode=self.config.exit_mode,
            trades=tuple(trades),
            window_end_exits=window_end_exits,
            boundary_violations=boundary_violations,
            signals_evaluated=signals_evaluated,
            signals_eligible=signals_eligible,
        )

    @exact
    def _simulate_single_trade(
        self,
        *,
        symbol: str,
        decision_ms: int,
        entry_bar: Kline,
        direction: str,
        d_stop_price: Decimal,
        atr_4h_entry: Decimal,
        barrier: StrongBarrierAssessment | None,
        m5_by_open: Mapping[int, Kline],
        bars_4h: Sequence[Kline],
        h4_by_close: Mapping[int, int],
        funding_by_ms: Mapping[int, Funding],
        outer_end_ms: int,
    ) -> SimulatedFlowTrade:
        sign = 1 if direction == "LONG" else -1
        entry_ms = entry_bar.open_ms
        # Execute entry at +5m bar open with adverse taker slippage
        raw_plan = self.exit_module.build_plan(
            direction=direction,
            entry_price=entry_bar.open,
            d_stop_price=d_stop_price,
            atr_4h=atr_4h_entry,
            barrier=barrier,
        )
        raw_qty = self.unit_risk_usdt / raw_plan.risk_per_base
        qty_init = round_grid(raw_qty, self.instrument.lot_step, up=False)
        if qty_init < self.instrument.minimum_quantity:
            qty_init = self.instrument.minimum_quantity

        entry_fill = fill(
            self.cost,
            time_ms=entry_ms,
            sign=sign,
            quantity=qty_init,
            reference_price=entry_bar.open,
            reason="ENTRY_NEXT_OPEN_5M",
            entry=True,
        )
        # Re-anchor exit plan to actual modeled entry fill price for exact R accounting
        plan = self.exit_module.build_plan(
            direction=direction,
            entry_price=entry_fill.price,
            d_stop_price=d_stop_price,
            atr_4h=atr_4h_entry,
            barrier=barrier,
        )

        fills: list[Fill] = [entry_fill]
        fundings: list[FundingCashflow] = []
        qty_open = qty_init
        stop_price = plan.initial_stop_price
        trail_active = False
        partial_filled = False
        pending_next_open_exit = False
        pending_exit_reason = ""
        watermark = entry_fill.price
        worst_price = entry_fill.price
        max_exit_ms = min(entry_ms + plan.max_hold_ms, outer_end_ms)
        exit_reason = "TIME_EXIT"
        exit_ms = max_exit_ms

        cur_open_ms = entry_ms
        is_entry_bar = True

        while cur_open_ms < max_exit_ms and qty_open > ZERO:
            bar = m5_by_open.get(cur_open_ms)
            if bar is None:
                raise SimulationDataGap(f"Missing 5m execution bar at {cur_open_ms} for {symbol}")

            # 1. NEXT_OPEN_GAP_STOP (skip on entry bar itself where entry just opened)
            if not is_entry_bar:
                gap_hit = (bar.open <= stop_price) if sign > 0 else (bar.open >= stop_price)
                if gap_hit:
                    reason = "TRAIL_GAP_STOP" if trail_active else "HARD_GAP_STOP"
                    fills.append(
                        fill(
                            self.cost,
                            time_ms=bar.open_ms,
                            sign=sign,
                            quantity=qty_open,
                            reference_price=bar.open,
                            reason=reason,
                        )
                    )
                    qty_open = ZERO
                    exit_reason = reason
                    exit_ms = bar.open_ms
                    break

                # 2. PENDING_NEXT_OPEN_EXIT (live venue parity if trail crossed close)
                if pending_next_open_exit:
                    fills.append(
                        fill(
                            self.cost,
                            time_ms=bar.open_ms,
                            sign=sign,
                            quantity=qty_open,
                            reference_price=bar.open,
                            reason=pending_exit_reason or "PENDING_NEXT_OPEN_EXIT",
                        )
                    )
                    qty_open = ZERO
                    exit_reason = pending_exit_reason or "PENDING_NEXT_OPEN_EXIT"
                    exit_ms = bar.open_ms
                    break

            # 3. INTERIOR_FUNDING (strictly inside bar: open_ms < f_ms < close_ms)
            # (8h settlements fall on 5m boundaries, handled cleanly at boundary step 7;
            # check open_ms if not entry bar and not already charged.)
            if not is_entry_bar and bar.open_ms in funding_by_ms:
                f_rec = funding_by_ms[bar.open_ms]
                fundings.append(
                    funding_cashflow(
                        f_rec,
                        sign=sign,
                        quantity=qty_open,
                        last_closed_price=bar.open,
                    )
                )

            # Update causal intrabar MAE / MFE tracking
            if sign > 0:
                if bar.high > watermark:
                    watermark = bar.high
                if bar.low < worst_price:
                    worst_price = bar.low
            else:
                if bar.low < watermark:
                    watermark = bar.low
                if bar.high > worst_price:
                    worst_price = bar.high

            # 4. INTRABAR_STOP_FIRST (conservative stop priority before any resting TP)
            stop_hit = (bar.low <= stop_price) if sign > 0 else (bar.high >= stop_price)
            if stop_hit:
                reason = "CHANDELIER_STOP" if trail_active else "HARD_STOP"
                fills.append(
                    fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=qty_open,
                        reference_price=stop_price,
                        reason=reason,
                    )
                )
                qty_open = ZERO
                exit_reason = reason
                exit_ms = bar.close_ms
                break

            # 5. RESTING_MAKER_TP (Trial #2 only; strict >= max(tick, 1bp), never on entry bar)
            if (
                not is_entry_bar
                and not partial_filled
                and plan.partial_tp_price is not None
                and plan.partial_tp_fraction > ZERO
                and isinstance(self.exit_module, StrongResistanceFrontRunExit)
                and self.exit_module.maker_partial_filled(
                    direction=direction, tp_price=plan.partial_tp_price, bar_5m=bar
                )
            ):
                clip_qty = round_grid(
                    qty_open * plan.partial_tp_fraction, self.instrument.lot_step, up=False
                )
                if clip_qty >= self.instrument.minimum_quantity and clip_qty < qty_open:
                    # Resting Maker fill: zero spread slippage, maker fee only
                    tp_price = plan.partial_tp_price
                    fills.append(
                        Fill(
                            time_ms=bar.close_ms,
                            reason="MAKER_PARTIAL_TP_55",
                            quantity=clip_qty,
                            reference_price=tp_price,
                            price=tp_price,
                            fee=clip_qty * tp_price * self.cost.maker_fee,
                            slippage=ZERO,
                            liquidity="MAKER",
                        )
                    )
                    qty_open -= clip_qty
                    partial_filled = True
                    # Move remaining 45% stop to breakeven + activate Chandelier
                    if plan.breakeven_after_partial:
                        be_stop = round_grid(
                            entry_fill.price, self.instrument.tick, up=(sign < 0)
                        )
                        stop_price = (
                            max(stop_price, be_stop) if sign > 0 else min(stop_price, be_stop)
                        )
                        trail_active = True

            # 6. CLOSED_BAR_TRAIL_UPDATE (strictly on finalized 4h closes, effective NEXT bar)
            if bar.close_ms in h4_by_close:
                h4_idx = h4_by_close[bar.close_ms]
                if h4_idx >= self.config.atr_period_4h:
                    h4_slice = bars_4h[max(0, h4_idx + 1 - self.config.indicator_window_4h) : h4_idx + 1]
                    atr_closed = atr_series(h4_slice, self.config.atr_period_4h)[-1]
                    mfe_r_now = sign * (watermark - entry_fill.price) / plan.risk_per_base
                    new_stop, new_active = self.exit_module.update_trail_stop(
                        direction=direction,
                        current_stop=stop_price,
                        watermark=watermark,
                        atr_4h_closed=atr_closed,
                        mfe_r=mfe_r_now,
                        trail_active=trail_active,
                    )
                    stop_price = new_stop
                    trail_active = new_active
                    # Live venue parity: if new stop already crossed by closed bar, exit next open
                    crossed = (bar.close <= stop_price) if sign > 0 else (bar.close >= stop_price)
                    if crossed:
                        pending_next_open_exit = True
                        pending_exit_reason = "CHANDELIER_CROSS_NEXT_OPEN"

            # 7. TIME_EXIT at max_exit_ms (on the final bar closing at max_exit_ms)
            if bar.close_ms >= max_exit_ms:
                if bar.close_ms in funding_by_ms:
                    fundings.append(
                        funding_cashflow(
                            funding_by_ms[bar.close_ms],
                            sign=sign,
                            quantity=qty_open,
                            last_closed_price=bar.close,
                        )
                    )
                reason = "TIME_EXIT_21D" if max_exit_ms == entry_ms + plan.max_hold_ms else "WINDOW_END"
                fills.append(
                    fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=qty_open,
                        reference_price=bar.close,
                        reason=reason,
                    )
                )
                qty_open = ZERO
                exit_reason = reason
                exit_ms = bar.close_ms
                break

            cur_open_ms += WIDTH_5M
            is_entry_bar = False

        # Compute exact R & PnL accounting
        exit_fills = fills[1:]
        gross_pnl = sum(
            (sign * (f.reference_price - entry_fill.reference_price) * f.quantity for f in exit_fills),
            ZERO,
        )
        total_fees = sum((f.fee for f in fills), ZERO)
        total_slippage = sum((f.slippage for f in fills), ZERO)
        funding_pnl = sum((fc.cashflow for fc in fundings), ZERO)
        net_pnl = gross_pnl - total_fees - total_slippage + funding_pnl
        denom_r = qty_init * plan.risk_per_base
        mfe_r = sign * (watermark - entry_fill.price) / plan.risk_per_base
        mae_r = sign * (worst_price - entry_fill.price) / plan.risk_per_base

        return SimulatedFlowTrade(
            symbol=symbol,
            direction=direction,
            exit_mode=plan.exit_mode,
            decision_ms=decision_ms,
            entry_ms=entry_ms,
            exit_ms=exit_ms,
            entry_price=entry_fill.price,
            initial_stop_price=plan.initial_stop_price,
            final_stop_price=stop_price,
            risk_per_base=plan.risk_per_base,
            initial_quantity=qty_init,
            fills=tuple(fills),
            funding=tuple(fundings),
            exit_reason=exit_reason,
            partial_tp_filled=partial_filled,
            chandelier_activated=trail_active,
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
            barrier_bucket=plan.barrier_bucket,
            entry_filter_flag_lt_0_8r=plan.entry_filter_flag_lt_0_8r,
        )


# ---------------------------------------------------------------------------
# Role 3: Quadratic Correlation-Variance Portfolio Sizing Helper
# (Strictly Separate from Unthrottled 1.0R Unit Evaluation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CorrelationMatrixSnapshot:
    """Causal shrunk & PSD-verified correlation matrix over trailing 30d 4h returns.

    Returns are intersected strictly on exact common ``close_ms`` across symbols
    (``FLOW-CORR-03``); ``aligned_pair_count`` records the number of contiguous aligned
    4H return pairs inside the trailing lookback window.
    """

    symbols: tuple[str, ...]
    decision_ms: int
    matrix: Mapping[tuple[str, str], Decimal]
    used_fallback: bool
    psd_verified: bool
    lookback_returns: int
    aligned_pair_count: int = 0
    min_overlap_returns: int = CORR_LOOKBACK_RETURNS_4H


def _require_finite_decimal_val(value: object, name: str) -> Decimal:
    if isinstance(value, (bool, float)) or not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal, got {value!r}")
    return value


def _direction_sign(direction: str) -> int:
    if direction == "LONG":
        return 1
    if direction == "SHORT":
        return -1
    raise ValueError(f"Direction must be 'LONG' or 'SHORT', got {direction!r}")


@exact
def _symmetric_min_eigenvalue(matrix_2d: Sequence[Sequence[Decimal]]) -> Decimal:
    """Compute exact minimum eigenvalue of a finite symmetric matrix via Jacobi rotations."""
    n = len(matrix_2d)
    if n == 0:
        raise ValueError("Cannot compute eigenvalues of empty matrix")
    a: list[list[Decimal]] = []
    for i in range(n):
        if len(matrix_2d[i]) != n:
            raise ValueError("Correlation matrix must be square")
        row: list[Decimal] = []
        for j in range(n):
            v = _require_finite_decimal_val(matrix_2d[i][j], f"matrix[{i}][{j}]")
            row.append(v)
        a.append(row)

    for i in range(n):
        for j in range(i + 1, n):
            if abs(a[i][j] - a[j][i]) > CORR_SYMMETRY_TOL:
                raise ValueError(
                    f"Effective signed correlation matrix is asymmetric at ({i}, {j}): "
                    f"{a[i][j]} vs {a[j][i]}"
                )
            # Symmetrize within tolerance to keep Jacobi numerically clean.
            avg = (a[i][j] + a[j][i]) / D(2)
            a[i][j] = avg
            a[j][i] = avg

    if n == 1:
        return a[0][0]

    eps = D("1e-20")
    max_iters = max(50, 100 * n * n)
    for _ in range(max_iters):
        p = 0
        q = 1
        max_off = ZERO
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off <= eps:
            break
        apq = a[p][q]
        app = a[p][p]
        aqq = a[q][q]
        tau = (aqq - app) / (D(2) * apq)
        if tau >= ZERO:
            t = D(1) / (tau + (D(1) + tau * tau).sqrt())
        else:
            t = -D(1) / (-tau + (D(1) + tau * tau).sqrt())
        c = D(1) / (D(1) + t * t).sqrt()
        s = t * c

        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = ZERO
        a[q][p] = ZERO
        for k in range(n):
            if k == p or k == q:
                continue
            akp = a[k][p]
            akq = a[k][q]
            a[k][p] = c * akp - s * akq
            a[p][k] = a[k][p]
            a[k][q] = s * akp + c * akq
            a[q][k] = a[k][q]

    return min(a[i][i] for i in range(n))


@exact
def _validate_effective_signed_matrix(matrix_2d: Sequence[Sequence[Decimal]]) -> Decimal:
    """Validate finiteness, symmetry, and PSD (min eigenvalue >= -1e-10) on effective matrix."""
    min_eig = _symmetric_min_eigenvalue(matrix_2d)
    if not min_eig.is_finite() or min_eig < -CORR_PSD_EIGENVALUE_TOL:
        raise ValueError(
            f"Effective signed correlation matrix is not PSD (min eigenvalue {min_eig} < -1e-10)"
        )
    return min_eig


@exact
def _is_psd_symmetric(symbols: Sequence[str], matrix: Mapping[tuple[str, str], Decimal]) -> bool:
    """Verify finiteness, symmetry, and PSD (min eigenvalue >= -1e-10) on a symbol matrix."""
    n = len(symbols)
    if n == 0:
        return False
    try:
        mat_2d = [[matrix[(symbols[i], symbols[j])] for j in range(n)] for i in range(n)]
        _validate_effective_signed_matrix(mat_2d)
    except (KeyError, ValueError):
        return False
    return True


@exact
def _uniform_correlation_matrix(
    symbols: Sequence[str], rho: Decimal
) -> Mapping[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = {}
    for a in symbols:
        for b in symbols:
            out[(a, b)] = D(1) if a == b else rho
    return MappingProxyType(out)


@exact
def compute_causal_correlation_matrix(
    bars_4h_by_symbol: Mapping[str, Sequence[Kline]],
    decision_ms: int,
    *,
    lookback_returns: int = CORR_LOOKBACK_RETURNS_4H,
    min_overlap: int | None = None,
    shrinkage: Decimal = CORR_SHRINKAGE_WEIGHT,
    shrinkage_target: Decimal = CORR_SHRINKAGE_TARGET,
) -> CorrelationMatrixSnapshot:
    """Compute causal trailing 30d (180 4h returns) correlation matrix, 15% shrunk to 0.85.

    Enforces exact ``close_ms`` intersection across all symbols before computing contiguous
    4H returns (``FLOW-CORR-03``). Triggers ``used_fallback=True`` whenever
    ``aligned_pair_count < min_overlap`` (default ``lookback_returns``).
    """
    symbols = tuple(sorted(bars_4h_by_symbol.keys()))
    if not symbols:
        raise ResearchError("At least one symbol is required for correlation matrix")
    if type(lookback_returns) is not int or lookback_returns < 2:
        raise ValueError("lookback_returns must be an integer >= 2")
    min_req = lookback_returns if min_overlap is None else min_overlap
    if type(min_req) is not int or min_req < 2 or min_req > lookback_returns:
        raise ValueError("min_overlap must be an integer in [2, lookback_returns]")

    # Enforce causal visibility and index bars by exact close_ms strictly inside trailing window.
    window_start_ms = decision_ms - lookback_returns * WIDTH_4H
    closes_by_sym: dict[str, dict[int, Decimal]] = {}
    for sym in symbols:
        seq = bars_4h_by_symbol[sym]
        _check_causal_visibility(seq, decision_ms)
        by_close: dict[int, Decimal] = {}
        for bar in seq:
            if window_start_ms <= bar.close_ms <= decision_ms:
                if bar.close_ms in by_close:
                    raise ValueError(f"Duplicate 4h close_ms {bar.close_ms} for {sym}")
                if not bar.close.is_finite() or bar.close <= ZERO:
                    continue
                by_close[bar.close_ms] = bar.close
        closes_by_sym[sym] = by_close

    # Exact common close_ms intersection across all symbols (FLOW-CORR-03).
    common_close_ms = sorted(
        set.intersection(*(set(closes_by_sym[sym].keys()) for sym in symbols))
    )
    aligned_pairs: list[tuple[int, int]] = []
    for idx in range(1, len(common_close_ms)):
        t_prev = common_close_ms[idx - 1]
        t_curr = common_close_ms[idx]
        if t_curr - t_prev == WIDTH_4H:
            aligned_pairs.append((t_prev, t_curr))
    if len(aligned_pairs) > lookback_returns:
        aligned_pairs = aligned_pairs[-lookback_returns:]
    aligned_pair_count = len(aligned_pairs)

    if aligned_pair_count < min_req:
        fb = _uniform_correlation_matrix(symbols, shrinkage_target)
        return CorrelationMatrixSnapshot(
            symbols=symbols,
            decision_ms=decision_ms,
            matrix=fb,
            used_fallback=True,
            psd_verified=True,
            lookback_returns=lookback_returns,
            aligned_pair_count=aligned_pair_count,
            min_overlap_returns=min_req,
        )

    returns_by_sym: dict[str, list[Decimal]] = {}
    for sym in symbols:
        by_close = closes_by_sym[sym]
        returns_by_sym[sym] = [
            (by_close[t_curr] - by_close[t_prev]) / by_close[t_prev]
            for t_prev, t_curr in aligned_pairs
        ]

    n_obs = D(aligned_pair_count)
    means = {sym: sum(rets, ZERO) / n_obs for sym, rets in returns_by_sym.items()}
    stds: dict[str, Decimal] = {}
    for sym, rets in returns_by_sym.items():
        var = sum(((r - means[sym]) ** 2 for r in rets), ZERO) / n_obs
        if var <= ZERO:
            fb = _uniform_correlation_matrix(symbols, shrinkage_target)
            return CorrelationMatrixSnapshot(
                symbols=symbols,
                decision_ms=decision_ms,
                matrix=fb,
                used_fallback=True,
                psd_verified=True,
                lookback_returns=lookback_returns,
                aligned_pair_count=aligned_pair_count,
                min_overlap_returns=min_req,
            )
        stds[sym] = var.sqrt()

    mat: dict[tuple[str, str], Decimal] = {}
    for i, si in enumerate(symbols):
        mat[(si, si)] = D(1)
        for j in range(i + 1, len(symbols)):
            sj = symbols[j]
            cov = sum(
                (
                    (returns_by_sym[si][k] - means[si]) * (returns_by_sym[sj][k] - means[sj])
                    for k in range(aligned_pair_count)
                ),
                ZERO,
            ) / n_obs
            rho_raw = cov / (stds[si] * stds[sj])
            rho_raw = max(D("-1"), min(D("1"), rho_raw))
            rho_shrunk = (D(1) - shrinkage) * rho_raw + shrinkage * shrinkage_target
            mat[(si, sj)] = rho_shrunk
            mat[(sj, si)] = rho_shrunk

    if not _is_psd_symmetric(symbols, mat):
        fb = _uniform_correlation_matrix(symbols, shrinkage_target)
        return CorrelationMatrixSnapshot(
            symbols=symbols,
            decision_ms=decision_ms,
            matrix=fb,
            used_fallback=True,
            psd_verified=True,
            lookback_returns=lookback_returns,
            aligned_pair_count=aligned_pair_count,
            min_overlap_returns=min_req,
        )

    return CorrelationMatrixSnapshot(
        symbols=symbols,
        decision_ms=decision_ms,
        matrix=MappingProxyType(mat),
        used_fallback=False,
        psd_verified=True,
        lookback_returns=lookback_returns,
        aligned_pair_count=aligned_pair_count,
        min_overlap_returns=min_req,
    )


@exact
def effective_signed_correlation(
    sym_a: str,
    dir_a: str,
    sym_b: str,
    dir_b: str,
    corr: CorrelationMatrixSnapshot,
) -> Decimal:
    """Direction-adjusted effective signed correlation between two positions.

    Fixes ``FLOW-CORR-01`` & ``FLOW-CORR-02``:
    - Computes true signed correlation ``rho_signed = s_a * s_b * rho_ab`` where
      ``s_a, s_b in {+1, -1}``. Opposite positions on negatively correlated assets
      (``s_a * s_b = -1, rho_ab < 0``) yield positive risk-adding ``|rho_ab| > 0``
      and are NEVER zeroed by ``max(0, rho)``.
    - When ``corr.used_fallback`` is ``True`` or the pair is missing from ``corr.matrix``,
      off-diagonal effective signed correlation is clamped to ``>= 0.0`` (zero
      unsubstantiated hedge credit).
    - Validates finiteness, symmetry, and ``[-1, 1]`` bounds fail-closed via ``ValueError``.
    """
    s_a = _direction_sign(dir_a)
    s_b = _direction_sign(dir_b)
    if sym_a == sym_b:
        if (sym_a, sym_a) in corr.matrix:
            diag_val = _require_finite_decimal_val(corr.matrix[(sym_a, sym_a)], "diag correlation")
            if abs(diag_val - D(1)) > CORR_SYMMETRY_TOL:
                raise ValueError(f"Diagonal correlation for {sym_a} must be 1, got {diag_val}")
        return D(s_a * s_b)

    has_ab = (sym_a, sym_b) in corr.matrix
    has_ba = (sym_b, sym_a) in corr.matrix
    if has_ab != has_ba:
        raise ValueError(f"Asymmetric correlation matrix: missing transpose for ({sym_a}, {sym_b})")
    if has_ab:
        rho_ab = _require_finite_decimal_val(corr.matrix[(sym_a, sym_b)], "rho_ab")
        rho_ba = _require_finite_decimal_val(corr.matrix[(sym_b, sym_a)], "rho_ba")
        if abs(rho_ab - rho_ba) > CORR_SYMMETRY_TOL:
            raise ValueError(
                f"Asymmetric correlation matrix for ({sym_a}, {sym_b}): {rho_ab} vs {rho_ba}"
            )
        if rho_ab < D("-1") - CORR_SYMMETRY_TOL or rho_ab > D("1") + CORR_SYMMETRY_TOL:
            raise ValueError(f"Correlation out of [-1, 1] for ({sym_a}, {sym_b}): {rho_ab}")
        rho = rho_ab
        is_fallback_pair = bool(corr.used_fallback)
    else:
        rho = CORR_SHRINKAGE_TARGET
        is_fallback_pair = True

    rho_signed = D(s_a * s_b) * rho
    if is_fallback_pair:
        # FLOW-CORR-02: Zero unsubstantiated hedge credit on fallback pairs (>= 0.0).
        if dir_a == dir_b:
            return max(rho_signed, CORR_SAME_DIR_FLOOR)
        return max(ZERO, rho_signed)

    if dir_a == dir_b:
        # Same-direction crash floor (conservative >= 0.50); preserves true rho_signed > 0.50.
        return max(rho_signed, CORR_SAME_DIR_FLOOR)

    # Opposite directions (s_a * s_b == -1):
    # FLOW-CORR-01: if rho < 0, rho_signed = |rho| > 0 is risk-adding (NEVER zeroed!).
    if rho_signed >= ZERO:
        return rho_signed
    # Genuine hedge on positively correlated assets: conservative 50% credit capped at 0.50.
    hedge_credit = min(CORR_OPP_DIR_CREDIT_MULT * (-rho_signed), CORR_OPP_DIR_CREDIT_CAP)
    return -hedge_credit


@exact
def portfolio_correlation_risk_r(
    positions: Sequence[tuple[str, str, Decimal]],
    corr: CorrelationMatrixSnapshot,
) -> Decimal:
    """Compute portfolio 1-sigma correlated risk ``R_port = sqrt(r^T Sigma_eff r)``.

    Enforces ``FLOW-CORR-04`` fail-closed validation:
    - Returns ``0`` ONLY for an explicitly empty portfolio.
    - Rejects non-finite inputs, negative risk weights, asymmetric/non-PSD effective signed
      correlation matrices (``min_eig < -1e-10``), or non-positive portfolio variance for
      non-empty portfolios with ``ValueError``.
    """
    n = len(positions)
    if n == 0:
        return ZERO

    validated: list[tuple[str, str, Decimal]] = []
    for idx, (sym, direction, r_weight) in enumerate(positions):
        _direction_sign(direction)
        rw = _require_finite_decimal_val(r_weight, f"positions[{idx}].risk_r")
        if rw < ZERO:
            raise ValueError(f"Negative risk weight at position {idx} ({sym}): {rw}")
        validated.append((sym, direction, rw))

    eff_matrix: list[list[Decimal]] = [
        [
            effective_signed_correlation(
                validated[i][0], validated[i][1], validated[j][0], validated[j][1], corr
            )
            for j in range(n)
        ]
        for i in range(n)
    ]
    _validate_effective_signed_matrix(eff_matrix)

    var = ZERO
    for i in range(n):
        r_i = validated[i][2]
        for j in range(n):
            var += r_i * validated[j][2] * eff_matrix[i][j]
    if not var.is_finite() or var <= ZERO:
        raise ValueError(
            f"Non-positive portfolio variance ({var}) for non-empty portfolio of {n} positions"
        )
    return var.sqrt()


@exact
def size_simultaneous_correlation_batch(
    candidates: Sequence[tuple[str, str]],
    corr: CorrelationMatrixSnapshot,
    *,
    base_unit_r: Decimal = D("1.0"),
    cluster_cap_r: Decimal = CORR_DEFAULT_CLUSTER_CAP_R,
) -> dict[str, Decimal]:
    """Symmetric batch scaling ``m_corr(k, rho_bar) = 1 / sqrt(1 + (k - 1) * rho_bar)``.

    For simultaneous same-direction entries, scales every leg symmetrically and enforces
    ``R_port <= cluster_cap_r``.
    """
    base_r = _require_finite_decimal_val(base_unit_r, "base_unit_r")
    cap_r = _require_finite_decimal_val(cluster_cap_r, "cluster_cap_r")
    if base_r <= ZERO or cap_r <= ZERO:
        raise ValueError("base_unit_r and cluster_cap_r must be strictly positive")
    if not candidates:
        return {}
    for _, d in candidates:
        _direction_sign(d)
    k = len(candidates)
    if k == 1:
        sym, d = candidates[0]
        # Validate single-leg diagonal/matrix integrity fail-closed.
        portfolio_correlation_risk_r([(sym, d, min(base_r, cap_r))], corr)
        return {sym: min(base_r, cap_r)}

    same_dir = len({d for _, d in candidates}) == 1
    if same_dir:
        pair_corrs: list[Decimal] = []
        for i in range(k):
            for j in range(i + 1, k):
                pair_corrs.append(
                    effective_signed_correlation(
                        candidates[i][0], candidates[i][1], candidates[j][0], candidates[j][1], corr
                    )
                )
        rho_bar = sum(pair_corrs, ZERO) / D(len(pair_corrs))
        denom_inner = D(1) + D(k - 1) * rho_bar
        if denom_inner <= ZERO:
            raise ValueError(f"Non-positive batch scaling variance denominator: {denom_inner}")
        m_corr = D(1) / denom_inner.sqrt()
        raw_r = base_r * m_corr
        tentative = [(sym, d, raw_r) for sym, d in candidates]
        r_port = portfolio_correlation_risk_r(tentative, corr)
        if r_port > cap_r:
            raw_r = raw_r * (cap_r / r_port)
        return {sym: raw_r for sym, _ in candidates}

    # Mixed-direction simultaneous batch: validate PSD via portfolio_correlation_risk_r
    tentative = [(sym, d, base_r) for sym, d in candidates]
    r_port = portfolio_correlation_risk_r(tentative, corr)
    scale = (cap_r / r_port) if (r_port > cap_r) else D(1)
    return {sym: base_r * scale for sym, _ in candidates}


@exact
def solve_marginal_correlation_budget(
    existing_positions: Sequence[tuple[str, str, Decimal]],
    candidate_symbol: str,
    candidate_direction: str,
    corr: CorrelationMatrixSnapshot,
    *,
    budget_r: Decimal = CORR_DEFAULT_CLUSTER_CAP_R,
    max_single_r: Decimal = D("1.0"),
) -> Decimal:
    """Exact closed-form staggered marginal variance budget: ``-b + sqrt(b^2 + (B^2 - R_old^2))``."""
    _direction_sign(candidate_direction)
    b_r = _require_finite_decimal_val(budget_r, "budget_r")
    max_r = _require_finite_decimal_val(max_single_r, "max_single_r")
    if b_r <= ZERO or max_r <= ZERO:
        raise ValueError("budget_r and max_single_r must be strictly positive")

    r_old = portfolio_correlation_risk_r(existing_positions, corr)
    # Validate PSD of the augmented (n+1) x (n+1) effective signed matrix including candidate.
    aug_legs = [(sym, d) for sym, d, _ in existing_positions] + [
        (candidate_symbol, candidate_direction)
    ]
    aug_eff = [
        [
            effective_signed_correlation(
                aug_legs[i][0], aug_legs[i][1], aug_legs[j][0], aug_legs[j][1], corr
            )
            for j in range(len(aug_legs))
        ]
        for i in range(len(aug_legs))
    ]
    _validate_effective_signed_matrix(aug_eff)

    r_old_sq = r_old * r_old
    budget_sq = b_r * b_r
    if r_old_sq >= budget_sq:
        return ZERO
    b = sum(
        (
            r_i * effective_signed_correlation(candidate_symbol, candidate_direction, sym_i, dir_i, corr)
            for sym_i, dir_i, r_i in existing_positions
        ),
        ZERO,
    )
    disc = b * b + (budget_sq - r_old_sq)
    if disc <= ZERO:
        return ZERO
    r_max = -b + disc.sqrt()
    if r_max <= ZERO:
        return ZERO
    return min(r_max, max_r)


# ---------------------------------------------------------------------------
# Read-Only SQLite Helpers (mode=ro&immutable=1, HOLDOUT = LOCKED)
# ---------------------------------------------------------------------------


def _open_readonly_dev_sqlite(sqlite_path: Path) -> tuple[sqlite3.Connection, dict[str, str]]:
    resolved = Path(sqlite_path).expanduser().resolve()
    with resolved.open("rb") as fh:
        header = fh.read(72)
    if (
        header.startswith(b"SQLite format 3\x00")
        and int.from_bytes(header[68:72], "big") == SEALED_APP_ID
    ):
        raise ResearchError("SEALED_FINAL_HOLDOUT cannot be opened in offline research")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    if app_id != APP_ID:
        conn.close()
        raise ResearchError(f"Unexpected SQLite application_id: {app_id:#x}")
    meta = dict(conn.execute("SELECT key, value FROM store_metadata").fetchall())
    if meta.get("role") != DEV_ONLY:
        conn.close()
        raise ResearchError(f"Expected DEV_ONLY store, got {meta.get('role')!r}")
    if int(meta["end_ms"]) > HOLDOUT_START_MS:
        conn.close()
        raise ResearchError("Store end_ms exceeds HOLDOUT_START_MS")
    return conn, meta


def _debounce_opportunities(
    decision_times_ms: Sequence[int], min_gap_ms: int
) -> list[int]:
    kept: list[int] = []
    last_ms: int | None = None
    for ts in sorted(decision_times_ms):
        if last_ms is None or ts - last_ms >= min_gap_ms:
            kept.append(ts)
            last_ms = ts
    return kept


# ---------------------------------------------------------------------------
# Part 2.1: FLOW_VOL_TREND_V1 Pre-Cut L1 Feasibility Scan (0 Trials, 0 Returns)
# ---------------------------------------------------------------------------


@exact
def _verify_causal_invariance_on_tape(
    symbol: str,
    bars_1d: Sequence[Kline],
    bars_4h: Sequence[Kline],
    probe_indices: Sequence[int],
    config: FlowVolTrendConfig,
) -> dict[str, Any]:
    """Verify truncated-tape invariance and unclosed-bar LookaheadError rejection."""
    d1_closes = [b.close_ms for b in bars_1d]
    probes_checked = 0
    invariance_mismatches = 0

    for h4_idx in probe_indices:
        if h4_idx < config.indicator_window_4h or h4_idx + 1 >= len(bars_4h):
            continue
        decision_ms = bars_4h[h4_idx].close_ms
        d1_end = bisect_right(d1_closes, decision_ms)
        if d1_end < WARMUP_V3:
            continue
        base_slice = MarketSlice(
            symbol,
            decision_ms,
            {
                "4h": tuple(bars_4h[h4_idx + 1 - config.indicator_window_4h : h4_idx + 1]),
                "1d": tuple(bars_1d[max(0, d1_end - max(WARMUP_V3, config.barrier_window_1d)) : d1_end]),
            },
        )
        ev_orig = evaluate_flow_vol_trend_signal(base_slice, config=config, compute_barrier=True)

        # Perturb future bar (h4_idx + 1) heavily in a separate copy; verify truncated slice unchanged
        future_bar = bars_4h[h4_idx + 1]
        perturbed_future = Kline(
            symbol=future_bar.symbol,
            frame=future_bar.frame,
            open_ms=future_bar.open_ms,
            close_ms=future_bar.close_ms,
            available_ms=future_bar.available_ms,
            open=future_bar.open * D("1.50"),
            high=future_bar.high * D("2.00"),
            low=future_bar.low * D("0.50"),
            close=future_bar.close * D("1.75"),
            volume=future_bar.volume * D("10"),
            quote_volume=(future_bar.quote_volume or D("1")) * D("10"),
            trade_count=future_bar.trade_count,
            taker_buy_volume=(future_bar.taker_buy_volume or ZERO),
            taker_buy_quote_volume=(future_bar.taker_buy_quote_volume or ZERO),
        )
        # Re-slice from tape containing perturbed future bar (strictly <= decision_ms)
        perturbed_h4 = (*bars_4h[: h4_idx + 1], perturbed_future)
        re_slice = MarketSlice(
            symbol,
            decision_ms,
            {
                "4h": tuple(
                    b for b in perturbed_h4 if b.available_ms <= decision_ms
                )[-config.indicator_window_4h :],
                "1d": tuple(bars_1d[max(0, d1_end - max(WARMUP_V3, config.barrier_window_1d)) : d1_end]),
            },
        )
        ev_re = evaluate_flow_vol_trend_signal(re_slice, config=config, compute_barrier=True)
        if ev_orig != ev_re:
            invariance_mismatches += 1
        probes_checked += 1

    # Verify unclosed future bar raises LookaheadError
    lookahead_blocked = False
    if len(bars_4h) > config.indicator_window_4h + 1:
        test_idx = config.indicator_window_4h
        decision_ms = bars_4h[test_idx].close_ms
        try:
            MarketSlice(
                symbol,
                decision_ms,
                {"4h": (bars_4h[test_idx], bars_4h[test_idx + 1])},
            )
        except LookaheadError:
            lookahead_blocked = True

    return {
        "probes_checked": probes_checked,
        "invariance_mismatches": invariance_mismatches,
        "lookahead_blocked": lookahead_blocked,
        "passed": probes_checked > 0 and invariance_mismatches == 0 and lookahead_blocked,
    }


@exact
def run_flow_vol_trend_l1_scan(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
    *,
    config: FlowVolTrendConfig | None = None,
) -> dict[str, Any]:
    """Execute 0-trial, outcome-blind pre-cut L1 feasibility scan on ``dev_research.sqlite``.

    Strictly zero forward return / PnL / outcome computation. ``HOLDOUT = LOCKED``.
    """
    cfg = config or FlowVolTrendConfig()
    plan = swing_macro_contiguous_plan(max_hold_ms=cfg.max_hold_ms)
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)

    conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    try:
        bars_4h_by_sym: dict[str, tuple[Kline, ...]] = {}
        bars_1d_by_sym: dict[str, tuple[Kline, ...]] = {}
        for sym in FLOW_TREND_UNIVERSE:
            rows_4h = conn.execute(
                "SELECT * FROM klines WHERE symbol=? AND frame='4h' AND available_ms < ? ORDER BY open_ms",
                (sym, HOLDOUT_START_MS),
            ).fetchall()
            rows_1d = conn.execute(
                "SELECT * FROM klines WHERE symbol=? AND frame='1d' AND available_ms < ? ORDER BY open_ms",
                (sym, HOLDOUT_START_MS),
            ).fetchall()
            bars_4h_by_sym[sym] = tuple(_decode("klines", r) for r in rows_4h)
            bars_1d_by_sym[sym] = tuple(_decode("klines", r) for r in rows_1d)
    finally:
        conn.close()

    def scan_partition(part_name: str) -> dict[str, Any]:
        entry_win = plan.entry_window(part_name)
        outer_win = plan.outer_window(part_name)

        total_4h_bars = 0
        valid_flow_4h_bars = 0
        boundary_violations = 0

        core_pass_before_corridor = 0
        corridor_pass = 0
        corridor_too_tight = 0
        corridor_too_wide = 0
        d_stop_bps_values: list[Decimal] = []

        router_state_counts_on_expansion: dict[str, int] = defaultdict(int)
        state_f_vetoes = 0

        raw_events: list[dict[str, Any]] = []
        raw_by_sym: dict[str, list[int]] = defaultdict(list)
        control_raw_by_sym: dict[str, list[int]] = defaultdict(list)
        quarter_raw: dict[str, int] = {q: 0 for q, _ in plan.quarters} if part_name == "OOS" else {}
        direction_raw: dict[str, int] = {"LONG": 0, "SHORT": 0}
        barrier_buckets_raw: dict[str, int] = defaultdict(int)

        for sym in FLOW_TREND_UNIVERSE:
            b4 = bars_4h_by_sym[sym]
            b1 = bars_1d_by_sym[sym]
            d1_closes = [b.close_ms for b in b1]

            for idx, bar in enumerate(b4):
                decision_ms = bar.close_ms
                if not entry_win.contains(decision_ms):
                    continue
                total_4h_bars += 1
                if (
                    bar.quote_volume is not None
                    and bar.taker_buy_quote_volume is not None
                    and bar.quote_volume > ZERO
                    and ZERO <= bar.taker_buy_quote_volume <= bar.quote_volume
                ):
                    valid_flow_4h_bars += 1

                if not verify_swing_macro_entry_boundary(
                    decision_ms, partition=part_name, max_hold_ms=cfg.max_hold_ms, plan=plan
                ):
                    boundary_violations += 1

                d1_end = bisect_right(d1_closes, decision_ms)
                slice_bars = {
                    "4h": b4[max(0, idx + 1 - cfg.indicator_window_4h) : idx + 1],
                    "1d": b1[max(0, d1_end - max(WARMUP_V3, cfg.barrier_window_1d)) : d1_end],
                }
                market = MarketSlice(sym, decision_ms, slice_bars)

                # Primary FLOW_VOL_TREND_V1 evaluation
                ev = evaluate_flow_vol_trend_signal(market, config=cfg, compute_barrier=True)
                if ev.router_v3_state != "NOT_EVALUATED":
                    router_state_counts_on_expansion[ev.router_v3_state] += 1
                if "ROUTER_V3_STATE_F_SHOCK_DISLOCATION" in ev.reasons:
                    state_f_vetoes += 1

                if ev.passed_core_rules_before_corridor:
                    core_pass_before_corridor += 1
                    if ev.d_stop_bps is not None:
                        d_stop_bps_values.append(ev.d_stop_bps)
                    if ev.passed_stop_corridor:
                        corridor_pass += 1
                    elif "VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT" in ev.reasons:
                        corridor_too_tight += 1
                    elif "VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE" in ev.reasons:
                        corridor_too_wide += 1

                if ev.eligible and ev.direction is not None:
                    q_label = plan.assign_quarter(decision_ms) if part_name == "OOS" else "DEV"
                    b_idx = plan.assign_block_index(decision_ms, partition=part_name)
                    bucket = ev.barrier.proximity_bucket if ev.barrier is not None else "PRICE_DISCOVERY"
                    raw_events.append(
                        {
                            "symbol": sym,
                            "decision_ms": decision_ms,
                            "direction": ev.direction,
                            "quarter": q_label,
                            "block_14d": b_idx,
                            "router_v3_state": ev.router_v3_state,
                            "d_stop_bps": str(ev.d_stop_bps.quantize(D("0.01"))) if ev.d_stop_bps else None,
                            "barrier_bucket": bucket,
                            "barrier_distance_r": (
                                str(ev.barrier.barrier_distance_r.quantize(D("0.001")))
                                if ev.barrier and ev.barrier.barrier_distance_r is not None
                                else None
                            ),
                            "entry_filter_flag_lt_0_8r": bool(
                                ev.barrier and ev.barrier.entry_filter_flag_lt_0_8r
                            ),
                        }
                    )
                    raw_by_sym[sym].append(decision_ms)
                    direction_raw[ev.direction] += 1
                    barrier_buckets_raw[bucket] += 1
                    if part_name == "OOS" and q_label is not None:
                        quarter_raw[q_label] += 1

                # Matched Control (no TBI_8h filter) — count only
                ev_ctrl = evaluate_flow_vol_trend_signal(
                    market, config=cfg, enable_flow_filter=False, compute_barrier=False
                )
                if ev_ctrl.eligible:
                    control_raw_by_sym[sym].append(decision_ms)

        # Conservative debouncing views (48h cluster debounce, 72h, and worst-case 21d/504h lower bound)
        debounced_views: dict[str, dict[str, Any]] = {}
        for label, gap_ms in (("48h", 48 * HOUR), ("72h", 72 * HOUR), ("504h_max_hold_lb", MAX_HOLD_MS)):
            kept_events: list[dict[str, Any]] = []
            by_sym_counts: dict[str, int] = {}
            by_q: dict[str, int] = {q: 0 for q, _ in plan.quarters} if part_name == "OOS" else {}
            by_bucket: dict[str, int] = defaultdict(int)
            blocks: set[int] = set()
            by_dir: dict[str, int] = {"LONG": 0, "SHORT": 0}
            for sym in FLOW_TREND_UNIVERSE:
                sym_events = [e for e in raw_events if e["symbol"] == sym]
                sym_events.sort(key=lambda e: e["decision_ms"])
                last_ms: int | None = None
                sym_kept = 0
                for e in sym_events:
                    if last_ms is None or e["decision_ms"] - last_ms >= gap_ms:
                        kept_events.append(e)
                        last_ms = e["decision_ms"]
                        sym_kept += 1
                        blocks.add(e["block_14d"])
                        by_bucket[e["barrier_bucket"]] += 1
                        by_dir[e["direction"]] += 1
                        if part_name == "OOS" and e["quarter"] is not None:
                            by_q[e["quarter"]] += 1
                by_sym_counts[sym] = sym_kept

            ctrl_total = sum(
                len(_debounce_opportunities(control_raw_by_sym[sym], gap_ms))
                for sym in FLOW_TREND_UNIVERSE
            )
            debounced_views[label] = {
                "total": len(kept_events),
                "by_symbol": by_sym_counts,
                "active_symbols": sum(1 for c in by_sym_counts.values() if c > 0),
                "by_direction": by_dir,
                "by_quarter": by_q,
                "active_quarters": sum(1 for c in by_q.values() if c > 0) if part_name == "OOS" else None,
                "q6_count": by_q.get("Q6", 0) if part_name == "OOS" else None,
                "active_14d_blocks": len(blocks),
                "barrier_proximity_breakdown": {
                    "LT_0_8R": by_bucket.get("LT_0_8R", 0),
                    "BETWEEN_0_8R_1_0R": by_bucket.get("BETWEEN_0_8R_1_0R", 0),
                    "BAND_1_0R_1_8R": by_bucket.get("BAND_1_0R_1_8R", 0),
                    "GT_1_8R": by_bucket.get("GT_1_8R", 0),
                    "PRICE_DISCOVERY": by_bucket.get("PRICE_DISCOVERY", 0),
                    "PRICE_DISCOVERY_OR_GT_1_8R": (
                        by_bucket.get("PRICE_DISCOVERY", 0) + by_bucket.get("GT_1_8R", 0)
                    ),
                },
                "no_flow_control_total": ctrl_total,
            }

        raw_blocks = {e["block_14d"] for e in raw_events}
        flow_completeness = (
            D(valid_flow_4h_bars) / D(total_4h_bars) if total_4h_bars > 0 else ZERO
        )
        corridor_pass_rate = (
            D(corridor_pass) / D(core_pass_before_corridor)
            if core_pass_before_corridor > 0
            else ZERO
        )
        sorted_stops = sorted(d_stop_bps_values)
        stop_summary = (
            {
                "count": len(sorted_stops),
                "min_bps": str(sorted_stops[0].quantize(D("0.01"))),
                "p10_bps": str(percentile(sorted_stops, D("0.10")).quantize(D("0.01"))),
                "median_bps": str(percentile(sorted_stops, D("0.50")).quantize(D("0.01"))),
                "p90_bps": str(percentile(sorted_stops, D("0.90")).quantize(D("0.01"))),
                "max_bps": str(sorted_stops[-1].quantize(D("0.01"))),
            }
            if sorted_stops
            else {"count": 0}
        )

        return {
            "partition": part_name,
            "entry_window_ms": [entry_win.start_ms, entry_win.end_ms],
            "outer_window_ms": [outer_win.start_ms, outer_win.end_ms],
            "total_4h_bars": total_4h_bars,
            "valid_flow_4h_bars": valid_flow_4h_bars,
            "flow_completeness": str(flow_completeness.quantize(D("0.000001"))),
            "boundary_violations": boundary_violations,
            "core_pass_before_corridor": core_pass_before_corridor,
            "corridor_pass": corridor_pass,
            "corridor_pass_rate": str(corridor_pass_rate.quantize(D("0.0001"))),
            "corridor_veto_too_tight_lt_260bps": corridor_too_tight,
            "corridor_veto_too_wide_gt_800bps": corridor_too_wide,
            "d_stop_bps_distribution": stop_summary,
            "router_v3_states_on_vol_expansion": dict(sorted(router_state_counts_on_expansion.items())),
            "router_v3_state_f_vetoes": state_f_vetoes,
            "raw_eligible": {
                "total": len(raw_events),
                "by_symbol": {sym: len(raw_by_sym[sym]) for sym in FLOW_TREND_UNIVERSE},
                "active_symbols": sum(1 for sym in FLOW_TREND_UNIVERSE if len(raw_by_sym[sym]) > 0),
                "by_direction": direction_raw,
                "by_quarter": quarter_raw,
                "active_quarters": (
                    sum(1 for c in quarter_raw.values() if c > 0) if part_name == "OOS" else None
                ),
                "q6_count": quarter_raw.get("Q6", 0) if part_name == "OOS" else None,
                "active_14d_blocks": len(raw_blocks),
                "total_possible_14d_blocks": plan.total_oos_blocks() if part_name == "OOS" else None,
                "barrier_proximity_breakdown": {
                    "LT_0_8R": barrier_buckets_raw.get("LT_0_8R", 0),
                    "BETWEEN_0_8R_1_0R": barrier_buckets_raw.get("BETWEEN_0_8R_1_0R", 0),
                    "BAND_1_0R_1_8R": barrier_buckets_raw.get("BAND_1_0R_1_8R", 0),
                    "GT_1_8R": barrier_buckets_raw.get("GT_1_8R", 0),
                    "PRICE_DISCOVERY": barrier_buckets_raw.get("PRICE_DISCOVERY", 0),
                    "PRICE_DISCOVERY_OR_GT_1_8R": (
                        barrier_buckets_raw.get("PRICE_DISCOVERY", 0)
                        + barrier_buckets_raw.get("GT_1_8R", 0)
                    ),
                },
                "no_flow_control_total": sum(
                    len(control_raw_by_sym[sym]) for sym in FLOW_TREND_UNIVERSE
                ),
            },
            "debounced": debounced_views,
        }

    oos_scan = scan_partition("OOS")
    dev_scan = scan_partition("DEV")

    # Causal invariance probe across all 3 symbols (strictly outcome-blind)
    invariance_by_sym: dict[str, Any] = {}
    for sym in FLOW_TREND_UNIVERSE:
        b4 = bars_4h_by_sym[sym]
        step = max(1, len(b4) // 12)
        probes = list(range(cfg.indicator_window_4h + 10, len(b4) - 2, step))[:10]
        invariance_by_sym[sym] = _verify_causal_invariance_on_tape(
            sym, bars_1d_by_sym[sym], b4, probes, cfg
        )
    causal_invariance_pass = all(v["passed"] for v in invariance_by_sym.values())

    # Evaluate Pragmatic L1 Gate on Contiguous OOS (using conservative 72h debounced AND checking 504h LB)
    # Primary pre-cut opportunity basis: 48h breakout-cluster debounced (also transparently reporting
    # raw, 72h, and worst-case 21d/504h single-position-per-symbol lower bound).
    oos_48h = oos_scan["debounced"]["48h"]
    oos_504h = oos_scan["debounced"]["504h_max_hold_lb"]
    gate_checks = {
        "flow_completeness_ge_99_5pct": D(oos_scan["flow_completeness"]) >= L1_MIN_FLOW_COMPLETENESS,
        "causal_invariance_pass": causal_invariance_pass,
        "opportunities_ge_30_raw": oos_scan["raw_eligible"]["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
        "opportunities_ge_30_debounced_48h": oos_48h["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
        "opportunities_ge_30_504h_lb": oos_504h["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
        "active_quarters_ge_4_of_6_48h": (oos_48h["active_quarters"] or 0) >= L1_MIN_ACTIVE_QUARTERS,
        "active_quarters_ge_4_of_6_504h_lb": (
            (oos_504h["active_quarters"] or 0) >= L1_MIN_ACTIVE_QUARTERS
        ),
        "q6_nonzero_48h": (oos_48h["q6_count"] or 0) > 0,
        "active_symbols_3_of_3_48h": oos_48h["active_symbols"] >= L1_MIN_ACTIVE_SYMBOLS,
        "active_14d_blocks_ge_12_48h": oos_48h["active_14d_blocks"] >= L1_MIN_ACTIVE_14D_BLOCKS,
        "active_14d_blocks_ge_12_504h_lb": (
            oos_504h["active_14d_blocks"] >= L1_MIN_ACTIVE_14D_BLOCKS
        ),
        "zero_boundary_violations": oos_scan["boundary_violations"] == 0,
    }
    # Pragmatic L1 verdict requires flow completeness, causal invariance, >=30 pre-cut eligible
    # opportunities (48h cluster-debounced), >=4/6 quarters, Q6 > 0, 3/3 symbols, >=12 active 14d
    # blocks, and 0 boundary violations.
    pragmatic_l1_pass = all(
        (
            gate_checks["flow_completeness_ge_99_5pct"],
            gate_checks["causal_invariance_pass"],
            gate_checks["opportunities_ge_30_debounced_48h"],
            gate_checks["active_quarters_ge_4_of_6_48h"],
            gate_checks["q6_nonzero_48h"],
            gate_checks["active_symbols_3_of_3_48h"],
            gate_checks["active_14d_blocks_ge_12_48h"],
            gate_checks["zero_boundary_violations"],
        )
    )

    spec = build_flow_vol_trend_spec(cfg)
    return {
        "schema_version": FLOW_TREND_SCHEMA_VERSION,
        "strategy_id": spec.strategy_id,
        "spec_hash": spec.spec_hash,
        "hvn_method": HVN_METHOD_LABEL,
        "trials_spent": 0,
        "forward_returns_computed": 0,
        "holdout_status": "LOCKED",
        "holdout_reads": 0,
        "oi_rows_read": 0,
        "store_metadata": meta,
        "causal_invariance": {
            "passed": causal_invariance_pass,
            "by_symbol": invariance_by_sym,
        },
        "oos_contiguous": oos_scan,
        "dev_diagnostic": dev_scan,
        "gate_checks": gate_checks,
        "l1_verdict": "L1_PASS" if pragmatic_l1_pass else "L1_FAIL",
    }


# ---------------------------------------------------------------------------
# Part 2.2: N2-HEDGED Stage 0 Funding Persistence Audit (Funding Table ONLY)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FundingCarryEpisode:
    """One contiguous Long-Spot / Short-Perp carry episode from funding table only."""

    symbol: str
    partition: str
    quarter: str | None
    trigger_ms: int
    exit_ms: int
    settlements_collected: int
    duration_days: Decimal
    gross_carry_bps: Decimal
    exit_reason: str
    entry_r24h_bps: Decimal
    exit_r72h_bps: Decimal


@exact
def extract_n2_hedged_episodes_from_funding(
    symbol: str,
    funding_rows: Sequence[Funding],
    *,
    window_start_ms: int,
    window_end_ms: int,
    partition_name: str,
    plan: SwingMacroContiguousPlan | None = None,
    max_settlements_cap: int | None = None,
) -> tuple[tuple[FundingCarryEpisode, ...], dict[str, Any]]:
    """Run causal Long-Spot/Short-Perp episode state machine on a symbol's funding table ONLY.

    Rules:
    - Entry when FLAT at settlement ``i`` (inside ``[window_start_ms, window_end_ms)``)
      if causal trailing 24h average (3 settles) ``r_24h >= +2.5 bps/8h``.
    - Carry accrues strictly causally starting on settlement ``i + 1`` (never on trigger settle ``i``).
    - Exit after collecting settlement ``j`` if:
      - causal trailing 72h average (9 settles) ``r_72h(j) < +0.5 bps/8h``, OR
      - 3 consecutive settles ``<= 0`` (``j-2, j-1, j``), OR
      - optional ``max_settlements_cap`` reached (diagnostic sensitivity only), OR
      - window right boundary reached (flagged ``WINDOW_END``).
    """
    active_plan = plan or swing_macro_contiguous_plan()
    rows = sorted(funding_rows, key=lambda r: r.funding_time_ms)
    rates_bps = [r.rate * BPS for r in rows]

    episodes: list[FundingCarryEpisode] = []
    in_pos = False
    trigger_idx = -1
    trigger_r24h = ZERO
    active_settlements_in_window = 0
    total_settlements_in_window = 0

    for idx, rec in enumerate(rows):
        ts = rec.funding_time_ms
        in_window = window_start_ms <= ts < window_end_ms
        if in_window:
            total_settlements_in_window += 1

        if idx < 8:  # need 9 settles for causal r_72h warmup
            continue

        r24h = (rates_bps[idx - 2] + rates_bps[idx - 1] + rates_bps[idx]) / D(3)
        r72h = sum(rates_bps[idx - 8 : idx + 1], ZERO) / D(9)
        three_nonpos = (
            rates_bps[idx - 2] <= ZERO and rates_bps[idx - 1] <= ZERO and rates_bps[idx] <= ZERO
        )

        if not in_pos:
            if in_window and r24h >= N2H_ENTRY_R24H_MIN_BPS:
                in_pos = True
                trigger_idx = idx
                trigger_r24h = r24h
        else:
            if ts >= window_end_ms:
                # Close at last settlement strictly inside window (idx - 1)
                close_idx = idx - 1
                if close_idx > trigger_idx:
                    collected = close_idx - trigger_idx
                    gross_bps = sum(rates_bps[trigger_idx + 1 : close_idx + 1], ZERO)
                    dur_days = D(rows[close_idx].funding_time_ms - rows[trigger_idx].funding_time_ms) / D(DAY)
                    r72_close = sum(rates_bps[close_idx - 8 : close_idx + 1], ZERO) / D(9)
                    episodes.append(
                        FundingCarryEpisode(
                            symbol=symbol,
                            partition=partition_name,
                            quarter=(
                                active_plan.assign_quarter(rows[trigger_idx].funding_time_ms)
                                if partition_name == "WF1_WF6"
                                else "DEV"
                            ),
                            trigger_ms=rows[trigger_idx].funding_time_ms,
                            exit_ms=rows[close_idx].funding_time_ms,
                            settlements_collected=collected,
                            duration_days=dur_days,
                            gross_carry_bps=gross_bps,
                            exit_reason="WINDOW_END",
                            entry_r24h_bps=trigger_r24h,
                            exit_r72h_bps=r72_close,
                        )
                    )
                in_pos = False
                break

            active_settlements_in_window += 1
            collected = idx - trigger_idx
            exit_reason: str | None = None
            if r72h < N2H_EXIT_R72H_LT_BPS:
                exit_reason = "R72H_LT_0_5_BPS"
            elif three_nonpos:
                exit_reason = "THREE_CONSEC_NONPOS"
            elif max_settlements_cap is not None and collected >= max_settlements_cap:
                exit_reason = f"MAX_HOLD_{max_settlements_cap}_SETTLES"

            if exit_reason is not None:
                gross_bps = sum(rates_bps[trigger_idx + 1 : idx + 1], ZERO)
                dur_days = D(ts - rows[trigger_idx].funding_time_ms) / D(DAY)
                episodes.append(
                    FundingCarryEpisode(
                        symbol=symbol,
                        partition=partition_name,
                        quarter=(
                            active_plan.assign_quarter(rows[trigger_idx].funding_time_ms)
                            if partition_name == "WF1_WF6"
                            else "DEV"
                        ),
                        trigger_ms=rows[trigger_idx].funding_time_ms,
                        exit_ms=ts,
                        settlements_collected=collected,
                        duration_days=dur_days,
                        gross_carry_bps=gross_bps,
                        exit_reason=exit_reason,
                        entry_r24h_bps=trigger_r24h,
                        exit_r72h_bps=r72h,
                    )
                )
                in_pos = False
                trigger_idx = -1

    # Handle open episode reaching end of available funding rows inside window
    if in_pos:
        close_idx = len(rows) - 1
        while close_idx > trigger_idx and rows[close_idx].funding_time_ms >= window_end_ms:
            close_idx -= 1
        if close_idx > trigger_idx:
            collected = close_idx - trigger_idx
            gross_bps = sum(rates_bps[trigger_idx + 1 : close_idx + 1], ZERO)
            dur_days = D(rows[close_idx].funding_time_ms - rows[trigger_idx].funding_time_ms) / D(DAY)
            r72_close = sum(rates_bps[close_idx - 8 : close_idx + 1], ZERO) / D(9)
            episodes.append(
                FundingCarryEpisode(
                    symbol=symbol,
                    partition=partition_name,
                    quarter=(
                        active_plan.assign_quarter(rows[trigger_idx].funding_time_ms)
                        if partition_name == "WF1_WF6"
                        else "DEV"
                    ),
                    trigger_ms=rows[trigger_idx].funding_time_ms,
                    exit_ms=rows[close_idx].funding_time_ms,
                    settlements_collected=collected,
                    duration_days=dur_days,
                    gross_carry_bps=gross_bps,
                    exit_reason="WINDOW_END",
                    entry_r24h_bps=trigger_r24h,
                    exit_r72h_bps=r72_close,
                )
            )

    duty_cycle = (
        D(active_settlements_in_window) / D(total_settlements_in_window)
        if total_settlements_in_window > 0
        else ZERO
    )
    return tuple(episodes), {
        "symbol": symbol,
        "total_settlements_in_window": total_settlements_in_window,
        "active_settlements_in_window": active_settlements_in_window,
        "active_duty_cycle": str(duty_cycle.quantize(D("0.0001"))),
        "episode_count": len(episodes),
    }


@exact
def _summarize_funding_episodes(
    episodes: Sequence[FundingCarryEpisode],
    symbol_stats: Mapping[str, Mapping[str, Any]],
    *,
    is_wf: bool,
) -> dict[str, Any]:
    durations = [ep.duration_days for ep in episodes]
    carries = [ep.gross_carry_bps for ep in episodes]
    ge_8d = [ep for ep in episodes if ep.duration_days >= N2H_MIN_DURATION_DAYS]
    ge_36 = [ep for ep in episodes if ep.gross_carry_bps >= N2H_VIP0_RT_BPS]
    ge_72 = [ep for ep in episodes if ep.gross_carry_bps >= N2H_MIN_MEDIAN_CARRY_BPS]
    window_end_cnt = sum(1 for ep in episodes if ep.exit_reason == "WINDOW_END")

    tot_active = sum(s["active_settlements_in_window"] for s in symbol_stats.values())
    tot_window = sum(s["total_settlements_in_window"] for s in symbol_stats.values())
    agg_duty = D(tot_active) / D(tot_window) if tot_window > 0 else ZERO

    by_quarter: dict[str, int] = (
        {f"WF{i}": 0 for i in range(1, 7)} if is_wf else {}
    )
    if is_wf:
        for ep in episodes:
            if ep.quarter and ep.quarter.startswith("Q"):
                by_quarter["WF" + ep.quarter[1:]] += 1

    def dist_summary(vals: Sequence[Decimal]) -> dict[str, Any]:
        if not vals:
            return {"count": 0}
        ordered = sorted(vals)
        mean_v = sum(ordered, ZERO) / D(len(ordered))
        return {
            "count": len(ordered),
            "min": str(ordered[0].quantize(D("0.01"))),
            "p25": str(percentile(ordered, D("0.25")).quantize(D("0.01"))),
            "median": str(percentile(ordered, D("0.50")).quantize(D("0.01"))),
            "mean": str(mean_v.quantize(D("0.01"))),
            "p75": str(percentile(ordered, D("0.75")).quantize(D("0.01"))),
            "max": str(ordered[-1].quantize(D("0.01"))),
        }

    median_carry = percentile(sorted(carries), D("0.50")) if carries else ZERO
    return {
        "episode_count": len(episodes),
        "episodes_ge_8d": len(ge_8d),
        "episodes_ge_36bps_vip0_be": len(ge_36),
        "episodes_ge_72bps_2x_vip0": len(ge_72),
        "window_end_episodes": window_end_cnt,
        "duration_days": dist_summary(durations),
        "gross_carry_bps": dist_summary(carries),
        "median_gross_carry_bps": str(median_carry.quantize(D("0.01"))),
        "active_duty_cycle_3coin_avg": str(agg_duty.quantize(D("0.0001"))),
        "by_symbol": {sym: dict(stat) for sym, stat in symbol_stats.items()},
        "by_quarter": by_quarter,
        "episodes": [
            {
                "symbol": ep.symbol,
                "quarter": ep.quarter,
                "trigger_ms": ep.trigger_ms,
                "exit_ms": ep.exit_ms,
                "settlements_collected": ep.settlements_collected,
                "duration_days": str(ep.duration_days.quantize(D("0.01"))),
                "gross_carry_bps": str(ep.gross_carry_bps.quantize(D("0.01"))),
                "exit_reason": ep.exit_reason,
                "entry_r24h_bps": str(ep.entry_r24h_bps.quantize(D("0.01"))),
                "exit_r72h_bps": str(ep.exit_r72h_bps.quantize(D("0.01"))),
            }
            for ep in episodes
        ],
    }


@exact
def run_n2_hedged_stage0_funding_audit(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
) -> dict[str, Any]:
    """Run ``N2-HEDGED`` Stage 0 funding-persistence audit reading ONLY the ``funding`` table.

    Strictly 0 trials, 0 price/kline reads, 0 OI reads, ``HOLDOUT = LOCKED``.
    """
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)
    plan = swing_macro_contiguous_plan()
    conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    try:
        funding_by_sym: dict[str, tuple[Funding, ...]] = {}
        cadence_missing: dict[str, int] = {}
        for sym in FLOW_TREND_UNIVERSE:
            # Query ONLY funding table columns (explicitly excluding mark_price for 0 price reads).
            rows = conn.execute(
                "SELECT symbol, funding_time_ms, available_ms, rate, interval_hours, availability_basis "
                "FROM funding WHERE symbol=? AND funding_time_ms < ? ORDER BY funding_time_ms",
                (sym, HOLDOUT_START_MS),
            ).fetchall()
            parsed: list[Funding] = []
            cadence = Cadence()
            missing = 0
            for r in rows:
                f = Funding(
                    symbol=r["symbol"],
                    funding_time_ms=r["funding_time_ms"],
                    available_ms=r["available_ms"],
                    rate=r["rate"],
                    mark_price=None,
                    interval_hours=r["interval_hours"],
                    availability_basis=r["availability_basis"],
                )
                missing += cadence.observe(f.funding_time_ms, f.interval_hours)
                parsed.append(f)
            funding_by_sym[sym] = tuple(parsed)
            cadence_missing[sym] = missing
    finally:
        conn.close()

    def audit_window(
        name: str, start_ms: int, end_ms: int, *, max_settles: int | None = None
    ) -> dict[str, Any]:
        all_eps: list[FundingCarryEpisode] = []
        sym_stats: dict[str, dict[str, Any]] = {}
        for sym in FLOW_TREND_UNIVERSE:
            eps, st = extract_n2_hedged_episodes_from_funding(
                sym,
                funding_by_sym[sym],
                window_start_ms=start_ms,
                window_end_ms=end_ms,
                partition_name=name,
                plan=plan,
                max_settlements_cap=max_settles,
            )
            all_eps.extend(eps)
            sym_stats[sym] = st
        all_eps.sort(key=lambda e: (e.trigger_ms, e.symbol))
        return _summarize_funding_episodes(all_eps, sym_stats, is_wf=(name == "WF1_WF6"))

    wf_primary = audit_window("WF1_WF6", OOS_RAW_START_MS, HOLDOUT_START_MS)
    wf_30d_capped = audit_window(
        "WF1_WF6", OOS_RAW_START_MS, HOLDOUT_START_MS, max_settles=90
    )
    dev_primary = audit_window("DEV", DEV_START_MS, OOS_RAW_START_MS)

    gate_ge_12_ep_8d = wf_primary["episodes_ge_8d"] >= N2H_MIN_EPISODES_GE_8D
    gate_med_carry_ge_72 = (
        wf_primary["episode_count"] > 0
        and D(wf_primary["median_gross_carry_bps"]) >= N2H_MIN_MEDIAN_CARRY_BPS
    )
    stage0_pass = gate_ge_12_ep_8d and gate_med_carry_ge_72

    return {
        "schema_version": "QUANT_RESEARCH_N2_HEDGED_STAGE0_AUDIT_V1",
        "trials_spent": 0,
        "price_reads": 0,
        "kline_rows_read": 0,
        "oi_rows_read": 0,
        "holdout_status": "LOCKED",
        "holdout_reads": 0,
        "store_metadata": meta,
        "funding_rows_by_symbol": {sym: len(rows) for sym, rows in funding_by_sym.items()},
        "funding_cadence_missing_by_symbol": cadence_missing,
        "wf1_wf6_primary": wf_primary,
        "wf1_wf6_30d_capped_diagnostic": {
            "episode_count": wf_30d_capped["episode_count"],
            "episodes_ge_8d": wf_30d_capped["episodes_ge_8d"],
            "median_gross_carry_bps": wf_30d_capped["median_gross_carry_bps"],
            "active_duty_cycle_3coin_avg": wf_30d_capped["active_duty_cycle_3coin_avg"],
        },
        "dev_diagnostic": dev_primary,
        "vip0_36bps_gate": {
            "required_episodes_ge_8d": N2H_MIN_EPISODES_GE_8D,
            "observed_episodes_ge_8d": wf_primary["episodes_ge_8d"],
            "pass_episodes_ge_8d": gate_ge_12_ep_8d,
            "required_median_gross_carry_bps": str(N2H_MIN_MEDIAN_CARRY_BPS),
            "observed_median_gross_carry_bps": wf_primary["median_gross_carry_bps"],
            "pass_median_gross_carry": gate_med_carry_ge_72,
        },
        "stage0_verdict": "STAGE0_PASS" if stage0_pass else "HARD_KILL_AT_0_TRIALS",
    }
