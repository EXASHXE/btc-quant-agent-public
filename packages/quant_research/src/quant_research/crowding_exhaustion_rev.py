"""QUANT v1.5 — ``CROWDING_EXHAUSTION_SWING_REV_V1`` Simulator, Matched Comparator & Grid Audit.

Strictly offline engineering, synthetic verification, and outcome-free metadata auditing:
- ``trials_spent = 0`` (``DSR_INCREMENT = 0``)
- ``forward_returns_computed = 0`` (zero empirical return/PnL computation)
- ``HOLDOUT = LOCKED`` (``holdout_reads = 0``, ``oi_rows_read = 0``)

Key components:
1. **Locked Signal Reuse + Fixed Matched Comparator:**
   - Primary treatment arm (``CROWDING_EXHAUSTION_SWING_REV_V1``) delegates directly to
     ``sci05_alpha_candidates.evaluate_crowding_exhaustion_rev_signal`` (zero modification
     to ``sci05_alpha_candidates.py`` or ``flow_vol_trend.py``).
   - Fixed matched comparator (``CROWDING_EXHAUSTION_PRICE_ONLY_CONTROL_V1``) retains the
     identical structural price overextension (``|close[t-1] - EMA_30(4h)| >= 2.0 * ATR_14``),
     bar-``t`` directional close rejection, Router V3 State F exclusion, ``[260, 800] bps``
     stop corridor, exit geometry, costs, and funding clock, while omitting ONLY the
     crowding-funding skew and ``TBI_4h`` taker-exhaustion filters.
2. **Chronological Event-Crossing Funding Accounting (``ChronologicalFundingCursor``):**
   - Aligned identically with ``FLOW`` V2 (``dd19c1b5``):
     - At each 5m open, evaluate ``NEXT_OPEN_GAP_STOP`` before ``PENDING_NEXT_OPEN_EXIT``.
     - Skip exact-open funding for a new entry OR a position that exits at that open.
     - For holdings that continue, post any deferred same-open settlement and all strictly
       interior off-grid settlements (``through_ms = bar.close_ms - 1``) in chronological
       event order before testing intrabar stops/targets.
     - Intrabar stop/target takes priority over funding at the exact modeled exit close.
     - At a time exit (``bar.close_ms >= max_exit_ms``), post any same-close settlement
       (``through_ms = bar.close_ms``) before liquidation.
     - On a continuing bar's exact close, defer exact-close funding to the next open's exit
       checks, guaranteeing at-most-once / exactly-once posting across multi-bar holds.
3. **Unambiguous Exit & Execution Semantics (``MEAN_REV_EMA30_OR_1_75R_5D_V1``):**
   - ``+5m`` delayed open (``NEXT_BAR_OPEN``, ``entry_delay_bars = 1``), unthrottled ``1.0R``
     unit risk, max one open position per symbol.
   - Structural stop ``d_stop = 2.5 * ATR_14(4h)`` in ``[260, 800] bps``, explicit mean-reversion
     target ``1.75R`` plus finalized-4H ``EMA_30(4h)`` reversion exit (effective strictly next
     5m open when open profit ``>= 0.50R``), ``120h`` (``5d``) max-hold cap, conservative
     ``CONSERVATIVE_STOP_FIRST`` precedence on same-bar ambiguity.
4. **Outcome-Free Expected-Grid Completeness & Funding Cadence Audit (``SCI05-F04``):**
   - Read-only ``dev_research.sqlite`` metadata scan reading timestamps, cadence, and volume
     validity ONLY (zero OHLC price columns, zero funding rates, zero OI, ``holdout_reads = 0``),
     reconciling observed rows against exact expected chronological calendar grids.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from random import Random
from types import MappingProxyType
from typing import Any

from quant_research.strategy_lab.regime_router_v3 import WARMUP_V3, RegimeStateV3

from ._common import DAY, FRAMES, HOUR, ZERO, D, ResearchError, decimal, exact, timestamp
from .baseline_b2 import InstrumentModel
from .causal import atr_series, ema, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill, funding_cashflow
from .data_store import MarketTape
from .flow_vol_trend import (
    DEFAULT_DEV_SQLITE_PATH,
    FLOW_TREND_UNIVERSE,
    HOLDOUT_START_MS,
    STOP_CORRIDOR_MAX_BPS,
    STOP_CORRIDOR_MIN_BPS,
    WARMUP_START_MS,
    WIDTH_4H,
    WIDTH_5M,
    SwingMacroContiguousPlan,
    _check_causal_visibility,
    _is_contiguous_tail,
    _open_readonly_dev_sqlite,
    evaluate_router_v3_state,
    exact_median,
    swing_macro_contiguous_plan,
)
from .funding import Cadence
from .interfaces import StrategySpec
from .metrics import deflated_sharpe_ratio, percentile, sharpe_profile
from .records import Funding, Kline, MarketSlice
from .sci05_alpha_candidates import (
    CR_ATR_PERIOD_4H,
    CR_EMA_PERIOD_4H,
    CR_FUNDING_BASELINE_SETTLES,
    CR_FUNDING_SHORT_SETTLES,
    CR_FUNDING_SKEW_MIN_BPS,
    CR_MAX_HOLD_HOURS,
    CR_STOP_ATR_MULT,
    CR_STRETCH_ATR_MULT,
    CR_TBI_4H_FLIP_THRESHOLD,
    CROWDING_REV_STRATEGY_ID,
    CrowdingExhaustionRevConfig,
    _check_funding_causal_visibility,
    build_crowding_exhaustion_rev_spec,
    compute_tbi_4h,
    evaluate_crowding_exhaustion_rev_signal,
)
from .simulator import CONSERVATIVE_STOP_FIRST, SimulationDataGap
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Identity, Governance & Locked Constants
# ---------------------------------------------------------------------------

CROWDING_SIM_SCHEMA_VERSION = "QUANT_RESEARCH_CROWDING_EXHAUSTION_SIM_V1"
CROWDING_AUDIT_SCHEMA_VERSION = "QUANT_RESEARCH_CROWDING_GRID_AUDIT_V1"
CROWDING_REV_CONTROL_ID = "CROWDING_EXHAUSTION_PRICE_ONLY_CONTROL_V1"
CROWDING_REV_SIM_VERSION = "1"
CROWDING_REV_LOCKED_SIGNAL_SPEC_HASH = (
    "6a00ff6480d40b705dda00a2269b8b84356f6e2395df299a5eec575d42263389"
)
CROWDING_FUNDING_EXIT_PRIORITY_V2 = "FLOW_V2_OPEN_EXIT_BEFORE_FUNDING_V1"

DAILY_MARKED_SHARPE_SCHEMA_VERSION = "QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1"
DAILY_RETURN_BASIS = "MARK_TO_MARKET_5M_CLOSE_EQUAL_RISK_1R"
DAILY_RETURN_UNITS = "NET_R_CHANGE_FIXED_INITIAL_RISK"
DEFAULT_COST_BASIS = "BASE_13BPS_ALL_TAKER_SIGNED_FUNDING"
DSR_STATUS_UNAVAILABLE = "UNAVAILABLE_INSUFFICIENT_COMPATIBLE_MARKED_SHARPE_SUMMARIES"
DSR_STATUS_COMPUTED = "COMPUTED_WITH_COMPATIBLE_SUMMARIES"

CROWDING_BOOTSTRAP_SEED = 20261207
CROWDING_BOOTSTRAP_RESAMPLES = 2000
CROWDING_BOOTSTRAP_BLOCK_DAYS: tuple[int, ...] = (5, 14, 21, 28)
CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS = 14

_CLOSE_PHASE_EXIT_REASONS = frozenset(
    {"HARD_STOP", "TRAIL_STOP", "TARGET_TP_1_75R", "TIME_EXIT_5D", "WINDOW_END"}
)
_TIME_EXIT_REASONS = frozenset({"TIME_EXIT_5D", "WINDOW_END"})

EXIT_MODE_MEAN_REV_V1 = "MEAN_REV_EMA30_OR_1_75R_5D_V1"
EXIT_MODE_MEAN_REV_TRAIL_V1 = "MEAN_REV_EMA30_OR_1_75R_TRAIL_5D_V1"

CR_DEFAULT_TARGET_R_MULT = D("1.75")
CR_DEFAULT_EMA_EXIT_MIN_PROFIT_R = D("0.50")
CR_DEFAULT_TRAIL_ACTIVATE_MFE_R = D("1.25")
CR_DEFAULT_TRAIL_ATR_MULT = D("2.5")
CR_DEFAULT_MAKER_TRADE_THROUGH_BPS = D("1")
CR_DEFAULT_ENTRY_DELAY_BARS = 1
CR_FUNDING_INTERVAL_8H_MS = 8 * HOUR

# Explicit canonical USD-M perpetual geometry (never silently defaulted across symbols)
CANONICAL_INSTRUMENTS: Mapping[str, InstrumentModel] = MappingProxyType(
    {
        "BTCUSDT": InstrumentModel(
            tick=D("0.1"),
            lot_step=D("0.001"),
            minimum_notional=D("5"),
            minimum_price=D("0.1"),
            minimum_quantity=D("0.001"),
        ),
        "ETHUSDT": InstrumentModel(
            tick=D("0.01"),
            lot_step=D("0.001"),
            minimum_notional=D("5"),
            minimum_price=D("0.01"),
            minimum_quantity=D("0.001"),
        ),
        "SOLUSDT": InstrumentModel(
            tick=D("0.001"),
            lot_step=D("0.1"),
            minimum_notional=D("5"),
            minimum_price=D("0.001"),
            minimum_quantity=D("0.1"),
        ),
    }
)

# Conservative Base CostModel: all-taker 5.0 bps fee + 1.5 bps adverse slip/side = 13.0 bps RT.
CROWDING_REV_BASE_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("1.5"),
    exit_slippage_bps=D("1.5"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# 1.5x Friction Stress: 7.5 bps taker fee + 2.25 bps adverse slip/side = 19.5 bps RT.
CROWDING_REV_1_5X_FRICTION_COSTS = CostModel(
    maker_fee=D("0.0003"),
    taker_fee=D("0.00075"),
    entry_slippage_bps=D("2.25"),
    exit_slippage_bps=D("2.25"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# Tier-3 All-Taker Stress: 5.0 bps taker fee + 4.0 bps adverse slip/side = 18.0 bps RT.
CROWDING_REV_TIER3_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("4.0"),
    exit_slippage_bps=D("4.0"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# Sensitivity-only Maker Target model (strict >= max(tick, 1bp) trade-through, 0 target slip).
CROWDING_REV_MAKER_TARGET_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("1.5"),
    exit_slippage_bps=D("1.5"),
    entry_liquidity="TAKER",
    target_liquidity="MAKER",
    exit_liquidity="TAKER",
)


def crowding_contiguous_plan(*, max_hold_hours: int = CR_MAX_HOLD_HOURS) -> SwingMacroContiguousPlan:
    """Return canonical ``SWING_MACRO_CONTIGUOUS`` plan with ``max_hold_hours`` outer-wall purge."""
    if type(max_hold_hours) is not int or max_hold_hours <= 0:
        raise ResearchError("max_hold_hours must be a positive integer")
    return swing_macro_contiguous_plan(max_hold_ms=max_hold_hours * HOUR)


def instrument_for_symbol(symbol: str) -> InstrumentModel:
    """Return explicit canonical instrument geometry for a supported universe symbol."""
    inst = CANONICAL_INSTRUMENTS.get(symbol)
    if inst is None:
        raise ResearchError(f"No canonical instrument geometry defined for symbol: {symbol!r}")
    return inst


# ---------------------------------------------------------------------------
# Immutable Simulator Configuration & Canonical StrategySpec
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CrowdingExhaustionSimConfig:
    """Complete immutable entry, corridor, comparator, and exit configuration."""

    # Entry & corridor parameters (exact parity with CrowdingExhaustionRevConfig)
    ema_period_4h: int = CR_EMA_PERIOD_4H
    atr_period_4h: int = CR_ATR_PERIOD_4H
    stretch_atr_mult: Decimal = CR_STRETCH_ATR_MULT
    funding_short_settles: int = CR_FUNDING_SHORT_SETTLES
    funding_baseline_settles: int = CR_FUNDING_BASELINE_SETTLES
    funding_skew_min_bps: Decimal = CR_FUNDING_SKEW_MIN_BPS
    tbi_4h_flip_threshold: Decimal = CR_TBI_4H_FLIP_THRESHOLD
    stop_atr_mult: Decimal = CR_STOP_ATR_MULT
    stop_corridor_min_bps: Decimal = STOP_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = STOP_CORRIDOR_MAX_BPS
    max_hold_hours: int = CR_MAX_HOLD_HOURS

    # Matched comparator switch (False omits crowding-funding & TBI_4h exhaustion filter ONLY)
    enable_crowding_flow_filter: bool = True

    # Explicit execution & exit parameters
    entry_delay_bars: int = CR_DEFAULT_ENTRY_DELAY_BARS
    target_r_mult: Decimal = CR_DEFAULT_TARGET_R_MULT
    ema_exit_enabled: bool = True
    ema_exit_min_profit_r: Decimal = CR_DEFAULT_EMA_EXIT_MIN_PROFIT_R
    trailing_enabled: bool = False
    trail_activate_mfe_r: Decimal = CR_DEFAULT_TRAIL_ACTIVATE_MFE_R
    trail_atr_mult: Decimal = CR_DEFAULT_TRAIL_ATR_MULT
    maker_trade_through_min_bps: Decimal = CR_DEFAULT_MAKER_TRADE_THROUGH_BPS
    intrabar_policy: str = CONSERVATIVE_STOP_FIRST

    def __post_init__(self) -> None:
        # Delegate entry/corridor validation to the locked L1 config class.
        _ = self.to_signal_config()
        if type(self.enable_crowding_flow_filter) is not bool:
            raise ResearchError("enable_crowding_flow_filter must be a bool")
        if type(self.entry_delay_bars) is not int or self.entry_delay_bars not in {0, 1, 2}:
            raise ResearchError("entry_delay_bars must be 0, 1, or 2 (5m bars)")
        for name in (
            "target_r_mult",
            "ema_exit_min_profit_r",
            "trail_activate_mfe_r",
            "trail_atr_mult",
            "maker_trade_through_min_bps",
        ):
            val = decimal(getattr(self, name))
            object.__setattr__(self, name, val)
        if self.target_r_mult <= ZERO:
            raise ResearchError("target_r_mult must be positive")
        if self.ema_exit_min_profit_r < ZERO:
            raise ResearchError("ema_exit_min_profit_r must be nonnegative")
        if self.trail_activate_mfe_r <= ZERO or self.trail_atr_mult <= ZERO:
            raise ResearchError("trail_activate_mfe_r and trail_atr_mult must be positive")
        if self.maker_trade_through_min_bps < ZERO:
            raise ResearchError("maker_trade_through_min_bps must be nonnegative")
        if self.intrabar_policy != CONSERVATIVE_STOP_FIRST:
            raise ResearchError("Only CONSERVATIVE_STOP_FIRST intrabar precedence is supported")

    def to_signal_config(self) -> CrowdingExhaustionRevConfig:
        """Project entry/corridor/hold fields into the locked L1 ``CrowdingExhaustionRevConfig``."""
        return CrowdingExhaustionRevConfig(
            ema_period_4h=self.ema_period_4h,
            atr_period_4h=self.atr_period_4h,
            stretch_atr_mult=self.stretch_atr_mult,
            funding_short_settles=self.funding_short_settles,
            funding_baseline_settles=self.funding_baseline_settles,
            funding_skew_min_bps=self.funding_skew_min_bps,
            tbi_4h_flip_threshold=self.tbi_4h_flip_threshold,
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
            CROWDING_REV_STRATEGY_ID
            if self.enable_crowding_flow_filter
            else CROWDING_REV_CONTROL_ID
        )

    @property
    def exit_mode(self) -> str:
        return EXIT_MODE_MEAN_REV_TRAIL_V1 if self.trailing_enabled else EXIT_MODE_MEAN_REV_V1

    @property
    def signal_spec_hash(self) -> str:
        """Canonical L1 signal spec hash (locked treatment hash or distinct price-only comparator hash)."""
        return build_crowding_signal_spec(self).spec_hash


def build_crowding_signal_spec(config: CrowdingExhaustionSimConfig | None = None) -> StrategySpec:
    """Build canonical entry-signal ``StrategySpec`` for treatment or matched comparator.

    - Treatment (``enable_crowding_flow_filter=True``) delegates directly to
      ``build_crowding_exhaustion_rev_spec`` to guarantee exact parity with the locked L1 hash
      (``6a00ff6480d40b705dda00a2269b8b84356f6e2395df299a5eec575d42263389``).
    - Matched price-only comparator (``enable_crowding_flow_filter=False``) emits its own
      distinct canonical ``StrategySpec`` binding ONLY its active price-stretch, rejection,
      regime, corridor, and hold parameters (omitting unused crowding/TBI thresholds).
    """
    cfg = config or CrowdingExhaustionSimConfig()
    if cfg.enable_crowding_flow_filter:
        return build_crowding_exhaustion_rev_spec(cfg.to_signal_config())
    return StrategySpec(
        strategy_id=CROWDING_REV_CONTROL_ID,
        version=CROWDING_REV_SIM_VERSION,
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=(
            "PRICE_STRETCH_EMA30_4H_V1",
            "PRICE_REJECTION_CLOSE_4H_V1",
        ),
        entry="CROWDING_EXHAUSTION_PRICE_ONLY_4H_V1",
        exit=EXIT_MODE_MEAN_REV_V1,
        parameters={
            "ema_period_4h": cfg.ema_period_4h,
            "atr_period_4h": cfg.atr_period_4h,
            "stretch_atr_mult": cfg.stretch_atr_mult,
            "stop_atr_mult": cfg.stop_atr_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_crowding_flow_filter": False,
        },
        warmup_bars={
            "1d": WARMUP_V3,
            "4h": cfg.required_4h_bars,
        },
    )


def build_crowding_sim_spec(config: CrowdingExhaustionSimConfig | None = None) -> StrategySpec:
    """Build canonical immutable ``StrategySpec`` covering all entry, corridor, and exit params."""
    cfg = config or CrowdingExhaustionSimConfig()
    factors = (
        (
            "PRICE_STRETCH_EMA30_4H_V1",
            "PRICE_REJECTION_CLOSE_4H_V1",
            "RELATIVE_FUNDING_CROWDING_SKEW_V1",
            "TBI_4H_EXHAUSTION_FLIP_V1",
        )
        if cfg.enable_crowding_flow_filter
        else (
            "PRICE_STRETCH_EMA30_4H_V1",
            "PRICE_REJECTION_CLOSE_4H_V1",
        )
    )
    warmup = {"1d": WARMUP_V3, "4h": cfg.required_4h_bars}
    if cfg.enable_crowding_flow_filter:
        warmup["funding"] = cfg.funding_baseline_settles
    return StrategySpec(
        strategy_id=cfg.strategy_id,
        version=CROWDING_REV_SIM_VERSION,
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=factors,
        entry=(
            "CROWDING_EXHAUSTION_SWING_REV_4H_V1"
            if cfg.enable_crowding_flow_filter
            else "CROWDING_EXHAUSTION_PRICE_ONLY_4H_V1"
        ),
        exit=cfg.exit_mode,
        parameters={
            "ema_period_4h": cfg.ema_period_4h,
            "atr_period_4h": cfg.atr_period_4h,
            "stretch_atr_mult": cfg.stretch_atr_mult,
            "funding_short_settles": cfg.funding_short_settles,
            "funding_baseline_settles": cfg.funding_baseline_settles,
            "funding_skew_min_bps": cfg.funding_skew_min_bps,
            "tbi_4h_flip_threshold": cfg.tbi_4h_flip_threshold,
            "stop_atr_mult": cfg.stop_atr_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_crowding_flow_filter": cfg.enable_crowding_flow_filter,
            "entry_delay_bars": cfg.entry_delay_bars,
            "target_r_mult": cfg.target_r_mult,
            "ema_exit_enabled": cfg.ema_exit_enabled,
            "ema_exit_min_profit_r": cfg.ema_exit_min_profit_r,
            "trailing_enabled": cfg.trailing_enabled,
            "trail_activate_mfe_r": cfg.trail_activate_mfe_r,
            "trail_atr_mult": cfg.trail_atr_mult,
            "maker_trade_through_min_bps": cfg.maker_trade_through_min_bps,
            "intrabar_policy": cfg.intrabar_policy,
            "funding_exit_priority": CROWDING_FUNDING_EXIT_PRIORITY_V2,
            "signal_spec_hash": cfg.signal_spec_hash,
        },
        warmup_bars=warmup,
    )


# ---------------------------------------------------------------------------
# Causal Entry Evaluation (Treatment via Locked L1 + Matched Price-Only Control)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CrowdingSignalEvaluation:
    """Deterministic causal evaluation record for treatment and matched comparator."""

    strategy_id: str
    symbol: str
    decision_ms: int
    eligible: bool
    direction: str | None
    reasons: tuple[str, ...]
    router_v3_state: str
    close_price: Decimal | None = None
    ema_30_4h: Decimal | None = None
    atr_14_4h: Decimal | None = None
    stretch_r: Decimal | None = None
    funding_skew_bps: Decimal | None = None
    tbi_4h: Decimal | None = None
    d_stop_price: Decimal | None = None
    d_stop_bps: Decimal | None = None
    passed_core_rules_before_corridor: bool = False
    passed_stop_corridor: bool = False
    passed_crowding_flow_filter: bool | None = None


@exact
def _extract_crowding_telemetry(
    market: MarketSlice,
    cfg: CrowdingExhaustionSimConfig,
    direction: str | None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None, Decimal | None, bool | None]:
    """Compute causal telemetry fields from an already validated ``MarketSlice``."""
    bars_4h = market.bars.get("4h", ())
    req_4h = cfg.required_4h_bars
    if len(bars_4h) < req_4h:
        return None, None, None, None, None, None
    h4 = bars_4h[-req_4h:]
    closes = tuple(b.close for b in h4)
    ema_seq = ema(closes, cfg.ema_period_4h)
    atr_seq = atr_series(h4, cfg.atr_period_4h)
    ema_curr = ema_seq[-1]
    atr_curr = atr_seq[-1]
    stretch_r = (
        (h4[-2].close - ema_seq[-2]) / atr_seq[-2]
        if atr_seq[-2] > ZERO
        else None
    )

    funding_skew_bps: Decimal | None = None
    if len(market.funding) >= cfg.funding_baseline_settles:
        fund_tail = market.funding[-cfg.funding_baseline_settles :]
        rates_bps = [f.rate * BPS for f in fund_tail]
        r_short = sum(rates_bps[-cfg.funding_short_settles :], ZERO) / D(cfg.funding_short_settles)
        med_base = exact_median(rates_bps)
        funding_skew_bps = r_short - med_base

    tbi_4h: Decimal | None = None
    try:
        tbi_4h = compute_tbi_4h(h4[-1])
    except ResearchError:
        tbi_4h = None

    passed_cf: bool | None = None
    if direction is not None and funding_skew_bps is not None and tbi_4h is not None:
        if direction == "SHORT":
            passed_cf = (
                funding_skew_bps >= cfg.funding_skew_min_bps
                and tbi_4h <= -cfg.tbi_4h_flip_threshold
            )
        else:
            passed_cf = (
                funding_skew_bps <= -cfg.funding_skew_min_bps
                and tbi_4h >= cfg.tbi_4h_flip_threshold
            )
    return ema_curr, atr_curr, stretch_r, funding_skew_bps, tbi_4h, passed_cf


@exact
def evaluate_crowding_entry_signal(
    market: MarketSlice,
    *,
    config: CrowdingExhaustionSimConfig | None = None,
) -> CrowdingSignalEvaluation:
    """Evaluate treatment (locked L1 reuse) or matched price-only comparator causally."""
    cfg = config or CrowdingExhaustionSimConfig()

    # Treatment arm: delegate directly to locked sci05_alpha_candidates evaluator for exact parity.
    if cfg.enable_crowding_flow_filter:
        sig_cfg = cfg.to_signal_config()
        ev = evaluate_crowding_exhaustion_rev_signal(market, config=sig_cfg)
        ema_curr = atr_curr = stretch_r = funding_skew_bps = tbi_4h = None
        passed_cf: bool | None = None
        if ev.router_v3_state != "NOT_EVALUATED" or ev.close_price is not None:
            ema_curr, atr_curr, stretch_r, funding_skew_bps, tbi_4h, passed_cf = (
                _extract_crowding_telemetry(market, cfg, ev.direction)
            )
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
            symbol=ev.symbol,
            decision_ms=ev.decision_ms,
            eligible=ev.eligible,
            direction=ev.direction,
            reasons=ev.reasons,
            router_v3_state=ev.router_v3_state,
            close_price=ev.close_price,
            ema_30_4h=ema_curr,
            atr_14_4h=atr_curr,
            stretch_r=stretch_r,
            funding_skew_bps=funding_skew_bps,
            tbi_4h=tbi_4h,
            d_stop_price=ev.d_stop_price,
            d_stop_bps=ev.d_stop_bps,
            passed_core_rules_before_corridor=ev.passed_core_rules_before_corridor,
            passed_stop_corridor=ev.passed_stop_corridor,
            passed_crowding_flow_filter=passed_cf,
        )

    # Fixed Matched Comparator: identical structural price setup, regime & corridor;
    # omits ONLY the relative funding crowding skew and TBI_4h taker-exhaustion filter.
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_4H != 0:
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("UNALIGNED_4H_DECISION_MS",),
            router_v3_state="NOT_EVALUATED",
        )

    bars_4h = market.bars.get("4h", ())
    bars_1d = market.bars.get("1d", ())
    funding = market.funding
    _check_causal_visibility(bars_4h, decision_ms)
    _check_causal_visibility(bars_1d, decision_ms)
    _check_funding_causal_visibility(funding, decision_ms)

    req_4h = cfg.required_4h_bars
    if len(bars_4h) < req_4h or len(bars_1d) < WARMUP_V3:
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )

    h4 = bars_4h[-req_4h:]
    if not _is_contiguous_tail(h4[-WARMUP_V3:], decision_ms, WIDTH_4H):
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_CONTIGUOUS_4H_TAIL",),
            router_v3_state=RegimeStateV3.UNKNOWN.value,
        )

    curr = h4[-1]
    prev = h4[-2]
    closes = tuple(b.close for b in h4)
    ema_seq = ema(closes, cfg.ema_period_4h)
    atr_seq = atr_series(h4, cfg.atr_period_4h)
    ema_prev = ema_seq[-2]
    ema_curr = ema_seq[-1]
    atr_prev = atr_seq[-2]
    atr_curr = atr_seq[-1]
    if atr_prev <= ZERO or atr_curr <= ZERO:
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
            ema_30_4h=ema_curr,
            atr_14_4h=atr_curr,
        )

    stretch_r = (prev.close - ema_prev) / atr_prev
    if stretch_r >= cfg.stretch_atr_mult:
        direction = "SHORT"
    elif stretch_r <= -cfg.stretch_atr_mult:
        direction = "LONG"
    else:
        return CrowdingSignalEvaluation(
            strategy_id=CROWDING_REV_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_PRICE_OVEREXTENSION",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
            ema_30_4h=ema_curr,
            atr_14_4h=atr_curr,
            stretch_r=stretch_r,
        )

    reasons: list[str] = []
    # Pure price-space directional rejection close (identical to treatment's price clause)
    if direction == "SHORT" and curr.close >= prev.close:
        reasons.append("NO_BEARISH_PRICE_REJECTION_CLOSE")
    elif direction == "LONG" and curr.close <= prev.close:
        reasons.append("NO_BULLISH_PRICE_REJECTION_CLOSE")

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

    _, _, _, funding_skew_bps, tbi_4h, passed_cf = _extract_crowding_telemetry(
        market, cfg, direction
    )
    return CrowdingSignalEvaluation(
        strategy_id=CROWDING_REV_CONTROL_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=curr.close,
        ema_30_4h=ema_curr,
        atr_14_4h=atr_curr,
        stretch_r=stretch_r,
        funding_skew_bps=funding_skew_bps,
        tbi_4h=tbi_4h,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=passed_core,
        passed_stop_corridor=passed_corridor,
        passed_crowding_flow_filter=passed_cf,
    )


# ---------------------------------------------------------------------------
# Chronological Event-Crossing Funding Accounting (prev_ts < f_ts <= curr_ts)
# ---------------------------------------------------------------------------


class ChronologicalFundingCursor:
    """Strictly monotonic funding-crossing cursor resilient to millisecond offsets.

    Guarantees:
    - Exact interval semantics: ``prev_ts < funding_time_ms <= curr_ts`` (or ``< curr_ts`` for
      strictly interior checks before intrabar exits).
    - Same-timestamp entry boundary: initialized with ``prev_ts = entry_ms`` so a settlement
      at ``funding_time_ms == entry_ms`` is NEVER charged.
    - Exactly-once charging across multi-bar holds regardless of millisecond jitter
      (e.g., ``07:59:59.997`` or ``08:00:00.005``).
    - Fail-closed validation on non-monotonic funding input.
    """

    def __init__(self, funding_rows: Sequence[Funding], *, start_ts: int) -> None:
        timestamp(start_ts)
        prev_f = -1
        for row in funding_rows:
            if row.funding_time_ms <= prev_f:
                raise ResearchError("Funding sequence must be strictly chronological")
            prev_f = row.funding_time_ms
        self._rows: tuple[Funding, ...] = tuple(funding_rows)
        self._times: tuple[int, ...] = tuple(row.funding_time_ms for row in self._rows)
        # Skip all events <= start_ts (strict entry_ms < funding_time_ms invariant).
        self._index: int = bisect_right(self._times, start_ts)
        self.prev_ts: int = start_ts

    @exact
    def collect_crossing(
        self,
        curr_ts: int,
        *,
        include_upper_boundary: bool,
        sign: int,
        quantity: Decimal,
        last_closed_price: Decimal | None,
        funding_multiplier: Decimal = D("1"),
        adverse_funding_only: bool = False,
    ) -> list[FundingCashflow]:
        """Collect all uncharged funding events crossed between ``prev_ts`` and ``curr_ts``."""
        timestamp(curr_ts)
        if curr_ts < self.prev_ts:
            raise ResearchError(
                f"Funding cursor cannot move backward: {curr_ts} < {self.prev_ts}"
            )
        charged: list[FundingCashflow] = []
        n_rows = len(self._rows)
        while self._index < n_rows:
            rec = self._rows[self._index]
            f_ts = rec.funding_time_ms
            if f_ts > curr_ts or (f_ts == curr_ts and not include_upper_boundary):
                break
            if f_ts > self.prev_ts and quantity > ZERO:
                cf = funding_cashflow(
                    rec,
                    sign=sign,
                    quantity=quantity,
                    last_closed_price=last_closed_price,
                    multiplier=funding_multiplier,
                )
                if adverse_funding_only and cf.cashflow > ZERO:
                    cf = FundingCashflow(
                        time_ms=cf.time_ms,
                        quantity=cf.quantity,
                        rate=cf.rate,
                        mark_price=cf.mark_price,
                        mark_basis=cf.mark_basis,
                        cashflow=ZERO,
                    )
                charged.append(cf)
                self.prev_ts = f_ts
            self._index += 1
        if include_upper_boundary and curr_ts > self.prev_ts:
            self.prev_ts = curr_ts
        return charged


# ---------------------------------------------------------------------------
# Explicit Exit Plan & Standalone Single-Symbol Simulator (Unthrottled 1.0R)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CrowdingExitPlan:
    """Resolved initial stop, mean-reversion target, and hold cap anchored at entry fill."""

    exit_mode: str
    initial_stop_price: Decimal
    target_price: Decimal
    risk_per_base: Decimal
    max_hold_ms: int


@dataclass(frozen=True, slots=True)
class SimulatedCrowdingTrade:
    """Completed unthrottled ``1.0R`` trade record from ``CrowdingExhaustionSimulator``."""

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
    target_price: Decimal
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
    passed_crowding_flow_filter: bool | None


@dataclass(frozen=True, slots=True)
class CrowdingSimulationResult:
    """Single-symbol deterministic replay output for treatment or matched comparator."""

    strategy_id: str
    spec_hash: str
    signal_spec_hash: str
    symbol: str
    exit_mode: str
    trades: tuple[SimulatedCrowdingTrade, ...]
    signals_evaluated: int
    signals_eligible: int
    suppressed_while_open: int
    ambiguous_intrabar_count: int
    window_end_exits: int
    boundary_violations: int
    funding_events_charged: int
    funding_proxy_events: int
    unit_risk_usdt: Decimal


@exact
def build_crowding_exit_plan(
    *,
    config: CrowdingExhaustionSimConfig,
    direction: str,
    entry_price: Decimal,
    d_stop_price: Decimal,
    tick: Decimal,
) -> CrowdingExitPlan:
    """Build deterministic initial stop & explicit ``target_r_mult`` mean-reversion target."""
    if direction not in {"LONG", "SHORT"}:
        raise ResearchError(f"Unsupported direction: {direction!r}")
    sign = 1 if direction == "LONG" else -1
    raw_stop = entry_price - sign * d_stop_price
    # Round stop conservatively away from entry (floor for LONG, ceil for SHORT).
    stop_price = round_grid(raw_stop, tick, up=(sign < 0))
    risk = sign * (entry_price - stop_price)
    if stop_price <= ZERO or risk <= ZERO:
        raise ResearchError("Invalid initial stop geometry")
    raw_target = entry_price + sign * config.target_r_mult * risk
    # Round target conservatively toward entry (floor for LONG, ceil for SHORT).
    target_price = round_grid(raw_target, tick, up=(sign < 0))
    if target_price <= ZERO or sign * (target_price - entry_price) <= ZERO:
        raise ResearchError("Invalid target price geometry")
    return CrowdingExitPlan(
        exit_mode=config.exit_mode,
        initial_stop_price=stop_price,
        target_price=target_price,
        risk_per_base=risk,
        max_hold_ms=config.max_hold_ms,
    )


class CrowdingExhaustionSimulator:
    """Self-contained causal single-symbol simulator for ``CROWDING_EXHAUSTION_SWING_REV_V1``.

    Invariants:
    - Strictly unthrottled ``1.0R`` unit-risk evaluation (zero portfolio throttling).
    - Max one open position per symbol at any instant.
    - ``NEXT_BAR_OPEN`` with ``entry_delay_bars`` (default ``+5m``).
    - Chronological event-crossing funding accounting (``prev_ts < funding_time_ms <= curr_ts``).
    - ``CONSERVATIVE_STOP_FIRST`` bar precedence (aligned identically with ``FLOW`` V2 ``dd19c1b5``):
      ``NEXT_OPEN_GAP_STOP -> PENDING_NEXT_OPEN_EXIT -> DEFERRED_OPEN_AND_INTERIOR_FUNDING
      (through_ms = bar.close_ms - 1) -> INTRABAR_STOP_FIRST -> INTRABAR_TARGET ->
      CLOSED_4H_EMA30_AND_TRAIL_UPDATE (effective strictly next 5m open) ->
      TIME_EXIT_BOUNDARY_FUNDING_AND_LIQUIDATION (through_ms = bar.close_ms)``.
      At a shared close/open timestamp on a continuing bar, exact-close funding is deferred
      to the next open's gap-stop and pending-exit checks.
    """

    def __init__(
        self,
        *,
        config: CrowdingExhaustionSimConfig | None = None,
        cost: CostModel = CROWDING_REV_BASE_COSTS,
        instrument: InstrumentModel | None = None,
        unit_risk_usdt: Decimal = D("100"),
        funding_multiplier: Decimal = D("1"),
        adverse_funding_only: bool = False,
    ) -> None:
        self.config = config or CrowdingExhaustionSimConfig()
        self.spec = build_crowding_sim_spec(self.config)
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
    def _target_filled_on_bar(
        self, *, direction: str, target_price: Decimal, bar_5m: Kline, tick: Decimal
    ) -> bool:
        if self.cost.target_liquidity == "MAKER":
            trade_through = max(
                tick,
                target_price * self.config.maker_trade_through_min_bps / BPS,
            )
            if direction == "LONG":
                return bar_5m.high >= target_price + trade_through
            return bar_5m.low <= target_price - trade_through
        if direction == "LONG":
            return bar_5m.high >= target_price
        return bar_5m.low <= target_price

    @exact
    def run(
        self,
        tape: MarketTape,
        *,
        entry_window: Window,
        outer_window: Window,
    ) -> CrowdingSimulationResult:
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
        fund_avail_times = [f.available_ms for f in funding_rows]

        trades: list[SimulatedCrowdingTrade] = []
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
            f_end = bisect_right(fund_avail_times, decision_ms)
            slice_bars = {
                "4h": bars_4h[max(0, h4_idx + 1 - req_4h) : h4_idx + 1],
                "1d": bars_1d[max(0, d1_end - WARMUP_V3) : d1_end],
            }
            slice_funding = funding_rows[
                max(0, f_end - self.config.funding_baseline_settles) : f_end
            ]
            market = MarketSlice(tape.symbol, decision_ms, slice_bars, funding=slice_funding)
            signals_evaluated += 1
            ev = evaluate_crowding_entry_signal(market, config=self.config)
            if (
                not ev.eligible
                or ev.direction is None
                or ev.d_stop_price is None
                or ev.d_stop_bps is None
            ):
                continue
            signals_eligible += 1

            # One open position per symbol at a time.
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
                passed_crowding_flow_filter=ev.passed_crowding_flow_filter,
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

        return CrowdingSimulationResult(
            strategy_id=self.config.strategy_id,
            spec_hash=self.spec.spec_hash,
            signal_spec_hash=self.config.signal_spec_hash,
            symbol=tape.symbol,
            exit_mode=self.config.exit_mode,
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
        passed_crowding_flow_filter: bool | None,
        instrument: InstrumentModel,
        m5_by_open: Mapping[int, Kline],
        bars_4h: Sequence[Kline],
        h4_by_close: Mapping[int, int],
        funding_rows: Sequence[Funding],
        outer_end_ms: int,
    ) -> SimulatedCrowdingTrade:
        sign = 1 if direction == "LONG" else -1
        entry_ms = entry_bar.open_ms

        raw_plan = build_crowding_exit_plan(
            config=self.config,
            direction=direction,
            entry_price=entry_bar.open,
            d_stop_price=d_stop_price,
            tick=instrument.tick,
        )
        raw_qty = self.unit_risk_usdt / raw_plan.risk_per_base
        qty_init = round_grid(raw_qty, instrument.lot_step, up=False)
        if qty_init < instrument.minimum_quantity:
            qty_init = instrument.minimum_quantity

        entry_fill = fill(
            self.cost,
            time_ms=entry_ms,
            sign=sign,
            quantity=qty_init,
            reference_price=entry_bar.open,
            reason="ENTRY_NEXT_OPEN_5M",
            entry=True,
        )
        # Re-anchor stop & target to actual modeled entry fill price for exact 1.0R accounting.
        plan = build_crowding_exit_plan(
            config=self.config,
            direction=direction,
            entry_price=entry_fill.price,
            d_stop_price=d_stop_price,
            tick=instrument.tick,
        )

        fills: list[Fill] = [entry_fill]
        fundings: list[FundingCashflow] = []
        funding_cursor = ChronologicalFundingCursor(funding_rows, start_ts=entry_ms)

        qty_open = qty_init
        stop_price = plan.initial_stop_price
        trail_active = False
        pending_next_open_exit = False
        pending_exit_reason = ""
        ambiguous_hit = False
        watermark = entry_fill.price
        worst_price = entry_fill.price
        last_closed_5m = prior_5m_close

        max_exit_ms = min(entry_ms + plan.max_hold_ms, outer_end_ms)
        exit_reason = "TIME_EXIT_5D"
        exit_ms = max_exit_ms

        cur_open_ms = entry_ms
        is_entry_bar = True
        req_4h = self.config.required_4h_bars

        while cur_open_ms < max_exit_ms and qty_open > ZERO:
            bar = m5_by_open.get(cur_open_ms)
            if bar is None:
                raise SimulationDataGap(f"Missing 5m execution bar at {cur_open_ms} for {symbol}")

            # 1. NEXT_OPEN_GAP_STOP (skip on entry bar where position just opened)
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

                # 2. PENDING_NEXT_OPEN_EXIT (4H EMA30 mean-reversion or trail cross)
                if pending_next_open_exit:
                    reason = pending_exit_reason or "PENDING_NEXT_OPEN_EXIT"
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

            # 3. DEFERRED_OPEN_AND_INTERIOR_FUNDING (through_ms = bar.close_ms - 1):
            # Position is continuing into this bar (did not exit at open via gap stop or pending
            # exit; new entry skips exact entry_ms via cursor start_ts=entry_ms). Post any deferred
            # same-open settlement and all strictly interior off-grid settlements in chronological
            # order using the last finalized 5m bar close before testing intrabar stops/targets.
            fundings.extend(
                funding_cursor.collect_crossing(
                    bar.close_ms - 1,
                    include_upper_boundary=True,
                    sign=sign,
                    quantity=qty_open,
                    last_closed_price=last_closed_5m,
                    funding_multiplier=self.funding_multiplier,
                    adverse_funding_only=self.adverse_funding_only,
                )
            )

            # Update causal intrabar MFE / MAE tracking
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

            # 4. INTRABAR_STOP_FIRST vs INTRABAR_TARGET (conservative stop priority on ambiguity)
            stop_hit = (bar.low <= stop_price) if sign > 0 else (bar.high >= stop_price)
            target_hit = (not is_entry_bar) and self._target_filled_on_bar(
                direction=direction,
                target_price=plan.target_price,
                bar_5m=bar,
                tick=instrument.tick,
            )
            if stop_hit and target_hit:
                ambiguous_hit = True

            if stop_hit:
                reason = "TRAIL_STOP" if trail_active else "HARD_STOP"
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

            if target_hit:
                reason = "TARGET_TP_1_75R"
                if self.cost.target_liquidity == "MAKER":
                    tp_fill = Fill(
                        time_ms=bar.close_ms,
                        reason=reason,
                        quantity=qty_open,
                        reference_price=plan.target_price,
                        price=plan.target_price,
                        fee=qty_open * plan.target_price * self.cost.maker_fee,
                        slippage=ZERO,
                        liquidity="MAKER",
                    )
                else:
                    tp_fill = fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=qty_open,
                        reference_price=plan.target_price,
                        reason=reason,
                        target=True,
                    )
                fills.append(tp_fill)
                qty_open = ZERO
                exit_reason = reason
                exit_ms = bar.close_ms
                break

            # 5. CLOSED_4H_EMA30_AND_TRAIL_UPDATE (strictly on finalized 4h closes, next-bar effect)
            if bar.close_ms in h4_by_close and bar.close_ms > entry_ms:
                h4_idx = h4_by_close[bar.close_ms]
                if h4_idx + 1 >= req_4h:
                    h4_slice = bars_4h[h4_idx + 1 - req_4h : h4_idx + 1]
                    h4_closed = h4_slice[-1]
                    if self.config.ema_exit_enabled:
                        ema_closed = ema(
                            tuple(b.close for b in h4_slice), self.config.ema_period_4h
                        )[-1]
                        reverted = sign * (h4_closed.close - ema_closed) >= ZERO
                        open_profit_r = sign * (h4_closed.close - entry_fill.price) / plan.risk_per_base
                        if reverted and open_profit_r >= self.config.ema_exit_min_profit_r:
                            pending_next_open_exit = True
                            pending_exit_reason = "EMA30_MEAN_REV_NEXT_OPEN"

                    if self.config.trailing_enabled and not pending_next_open_exit:
                        atr_closed = atr_series(h4_slice, self.config.atr_period_4h)[-1]
                        mfe_r_now = sign * (watermark - entry_fill.price) / plan.risk_per_base
                        if trail_active or mfe_r_now >= self.config.trail_activate_mfe_r:
                            trail_active = True
                            raw_cand = watermark - sign * self.config.trail_atr_mult * atr_closed
                            cand_stop = round_grid(raw_cand, instrument.tick, up=(sign < 0))
                            stop_price = (
                                max(stop_price, cand_stop)
                                if sign > 0
                                else min(stop_price, cand_stop)
                            )
                            crossed = (
                                (bar.close <= stop_price)
                                if sign > 0
                                else (bar.close >= stop_price)
                            )
                            if crossed:
                                pending_next_open_exit = True
                                pending_exit_reason = "TRAIL_CROSS_NEXT_OPEN"

            # 6. Finalize current 5m bar mark. On continuing bars, defer any exact-close funding at
            # bar.close_ms to the next bar's open (after gap-stop & pending-exit checks), matching
            # FLOW V2 exactly-once priority.
            last_closed_5m = bar.close

            # 7. TIME_EXIT at max_exit_ms: post any same-close settlement (through_ms = bar.close_ms)
            # before liquidation.
            if bar.close_ms >= max_exit_ms:
                fundings.extend(
                    funding_cursor.collect_crossing(
                        bar.close_ms,
                        include_upper_boundary=True,
                        sign=sign,
                        quantity=qty_open,
                        last_closed_price=bar.close,
                        funding_multiplier=self.funding_multiplier,
                        adverse_funding_only=self.adverse_funding_only,
                    )
                )
                reason = (
                    "TIME_EXIT_5D"
                    if max_exit_ms == entry_ms + plan.max_hold_ms
                    else "WINDOW_END"
                )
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

        return SimulatedCrowdingTrade(
            strategy_id=self.config.strategy_id,
            symbol=symbol,
            direction=direction,
            exit_mode=plan.exit_mode,
            decision_ms=decision_ms,
            entry_ms=entry_ms,
            exit_ms=exit_ms,
            entry_price=entry_fill.price,
            initial_stop_price=plan.initial_stop_price,
            final_stop_price=stop_price,
            target_price=plan.target_price,
            risk_per_base=plan.risk_per_base,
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
            passed_crowding_flow_filter=passed_crowding_flow_filter,
        )


def build_matched_comparator_config(
    treatment_config: CrowdingExhaustionSimConfig | None = None,
) -> CrowdingExhaustionSimConfig:
    """Return the fixed matched price-only comparator config mirroring ``treatment_config``."""
    cfg = treatment_config or CrowdingExhaustionSimConfig()
    return CrowdingExhaustionSimConfig(
        ema_period_4h=cfg.ema_period_4h,
        atr_period_4h=cfg.atr_period_4h,
        stretch_atr_mult=cfg.stretch_atr_mult,
        funding_short_settles=cfg.funding_short_settles,
        funding_baseline_settles=cfg.funding_baseline_settles,
        funding_skew_min_bps=cfg.funding_skew_min_bps,
        tbi_4h_flip_threshold=cfg.tbi_4h_flip_threshold,
        stop_atr_mult=cfg.stop_atr_mult,
        stop_corridor_min_bps=cfg.stop_corridor_min_bps,
        stop_corridor_max_bps=cfg.stop_corridor_max_bps,
        max_hold_hours=cfg.max_hold_hours,
        enable_crowding_flow_filter=False,
        entry_delay_bars=cfg.entry_delay_bars,
        target_r_mult=cfg.target_r_mult,
        ema_exit_enabled=cfg.ema_exit_enabled,
        ema_exit_min_profit_r=cfg.ema_exit_min_profit_r,
        trailing_enabled=cfg.trailing_enabled,
        trail_activate_mfe_r=cfg.trail_activate_mfe_r,
        trail_atr_mult=cfg.trail_atr_mult,
        maker_trade_through_min_bps=cfg.maker_trade_through_min_bps,
        intrabar_policy=cfg.intrabar_policy,
    )


# ---------------------------------------------------------------------------
# Daily MTM Equity & Paired Daily-Grid Comparator Helpers (Equal-Risk 1.0R)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DailyMtmRow:
    """One UTC calendar day on the equal-risk ``1.0R`` mark-to-market & realized grid."""

    day_index: int
    day_start_ms: int
    cutoff_ms_exclusive: int
    realized_cum_r: Decimal
    realized_equity_r: Decimal
    unrealized_r: Decimal
    equity_r: Decimal
    daily_delta_r: Decimal
    daily_return: Decimal
    drawdown_r: Decimal
    realized_drawdown_r: Decimal
    open_positions_at_close: int = 0
    had_position: bool = False
    had_booked_event: bool = False


@dataclass(frozen=True, slots=True)
class DailyDrawdownSummary:
    """Calendar-aligned marked and realized maximum drawdowns in fixed ``1.0R`` units."""

    marked_max_drawdown_r: Decimal
    realized_max_drawdown_r: Decimal


@dataclass(frozen=True, slots=True)
class DailyActivitySummary:
    """Actual position and booked-event activity counts across a UTC MTM calendar."""

    admitted_utc_days: int
    active_position_days: int
    open_at_close_days: int
    active_event_days: int
    active_position_or_event_days: int
    nonzero_mtm_days: int


def canonical_decimal_str(value: Decimal | None) -> str | None:
    """FLOW-V2-identical canonical Decimal string (no scientific notation, no trailing zeros)."""
    if value is None:
        return None
    val = decimal(value)
    if val == ZERO:
        return "0"
    text = format(val, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@exact
def build_daily_mtm_series(
    results_by_symbol: Mapping[str, CrowdingSimulationResult],
    tapes_by_symbol: Mapping[str, MarketTape],
    *,
    outer_window: Window,
    initial_equity_r: Decimal = D("100"),
    required_symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
) -> tuple[DailyMtmRow, ...]:
    """Build exact equal-risk ``1.0R`` daily MTM & realized series across every UTC day.

    Alignment with ``FLOW`` V2 & ``CROWD-F01..F03``:
    - Enforces complete universe coverage (``required_symbols``, default ``BTCUSDT/ETHUSDT/SOLUSDT``)
      across both ``results_by_symbol`` and ``tapes_by_symbol`` before constructing MTM rows
      (fail closed with ``ResearchError`` / ``ValueError`` if any required symbol is missing).
    - Realized cashflows (entry fee, signed funding cashflows, exit PnL minus exit fee) are
      divided by each trade's ``initial_quantity * risk_per_base`` to obtain ``R`` increments.
    - Close-phase fills at an exact UTC midnight cut (``23:55-00:00 UTC`` bar close) and any
      corresponding time-exit funding belong to the UTC day whose bar just finished.
    - Open-phase fills (entry, gap stops, pending next-open exits) and continuing exact-open
      funding at ``00:00:00Z`` belong to the new UTC day. Off-grid funding belongs to its
      UTC event day ``time_ms // DAY``.
    - Every UTC day cut ``cut = (day + 1) * DAY`` MUST have an exact finalized ``23:55-00:00``
      UTC 5m bar (``open_ms == cut - WIDTH_5M``, ``close_ms == cut``, ``available_ms <= cut``)
      for every symbol. Missing day-cut marks fail closed with ``SimulationDataGap``
      (subclass of ``ResearchError`` / ``ValueError``) — zero ``cut - 5m`` fallback, zero
      forward-fill, and zero flat-return imputation.
    - Tracks explicit position/event activity per UTC day (``open_positions_at_close``,
      ``had_position``, ``had_booked_event``) rather than inferring activity solely from
      nonzero daily returns.
    - Primary risk-normalized daily return is ``daily_delta_r = E_t - E_{t-1}`` in net R/day
      (``NET_R_CHANGE_FIXED_INITIAL_RISK``); ``daily_return = daily_delta_r / initial_equity_r``
      is retained solely for fixed-equity percentage display.
    - Computes both ``drawdown_r`` (marked equity high-water mark) and ``realized_drawdown_r``
      (booked cashflows alone, including fees and funding) on the exact same UTC calendar.
    """
    init_eq = decimal(initial_equity_r)
    if init_eq <= ZERO:
        raise ResearchError("initial_equity_r must be positive")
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

    def _book_day(ts_ms: int, *, close_phase: bool = False) -> int:
        day = (ts_ms // DAY - 1) if (close_phase and ts_ms % DAY == 0) else (ts_ms // DAY)
        if day < first_day or day > last_day_incl:
            raise ResearchError(
                f"Booked event timestamp {ts_ms} (day {day}) lies outside outer_window "
                f"[{first_day}, {last_day_incl}]"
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
        # Fail-closed exact 23:55-00:00 UTC day-cut mark index (ZERO cut-5m fallback / imputation).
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
            sign = 1 if trade.direction == "LONG" else -1
            denom_r = trade.initial_quantity * trade.risk_per_base
            entry_fill = trade.fills[0]
            # Entry is always open-phase; book entry fee on entry UTC day.
            start_day = _book_day(entry_fill.time_ms, close_phase=False)
            daily_realized_r[start_day] += -entry_fill.fee / denom_r
            had_booked_event[start_day] = True
            # Book each signed funding cashflow on its UTC event day (or close-phase day for
            # exact-midnight time-exit settlement paired with close-phase liquidation).
            is_time_exit = trade.exit_reason in _TIME_EXIT_REASONS
            for fc in trade.funding:
                fc_close_phase = is_time_exit and fc.time_ms == trade.exit_ms
                fc_day = _book_day(fc.time_ms, close_phase=fc_close_phase)
                daily_realized_r[fc_day] += fc.cashflow / denom_r
                had_booked_event[fc_day] = True
            # Book realized exit PnL (using actual modeled fill prices) minus exit fee.
            exit_is_close_phase = trade.exit_reason in _CLOSE_PHASE_EXIT_REASONS
            for ex in trade.fills[1:]:
                ex_close_phase = ex.reason in _CLOSE_PHASE_EXIT_REASONS
                ex_day = _book_day(ex.time_ms, close_phase=ex_close_phase)
                pnl_usdt = sign * (ex.price - entry_fill.price) * ex.quantity - ex.fee
                daily_realized_r[ex_day] += pnl_usdt / denom_r
                had_booked_event[ex_day] = True

            # Mark open position at every UTC day cut strictly prior to the trade's exit day,
            # and record actual position occupancy for every UTC day [start_day, end_day].
            end_day = _book_day(trade.exit_ms, close_phase=exit_is_close_phase)
            for day in range(start_day, end_day + 1):
                had_position[day] = True
            for day in range(start_day, end_day):
                mark_px = marks_cache[(sym, day)]
                unrealized_r[day] += (
                    sign * trade.initial_quantity * (mark_px - entry_fill.price) / denom_r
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
    return tuple(rows)


def summarize_daily_activity(series: Sequence[DailyMtmRow]) -> DailyActivitySummary:
    """Summarize explicit position/event occupancy days vs nonzero MTM return days."""
    if not series:
        raise ResearchError("Cannot summarize activity on an empty DailyMtmRow series")
    active_pos = sum(1 for row in series if row.had_position or row.open_positions_at_close > 0)
    open_close = sum(1 for row in series if row.open_positions_at_close > 0)
    active_ev = sum(1 for row in series if row.had_booked_event)
    active_any = sum(
        1
        for row in series
        if row.had_position or row.had_booked_event or row.open_positions_at_close > 0
    )
    nonzero_mtm = sum(1 for row in series if row.daily_delta_r != ZERO)
    return DailyActivitySummary(
        admitted_utc_days=len(series),
        active_position_days=active_pos,
        open_at_close_days=open_close,
        active_event_days=active_ev,
        active_position_or_event_days=active_any,
        nonzero_mtm_days=nonzero_mtm,
    )


@exact
def compute_daily_drawdowns_r(series: Sequence[DailyMtmRow]) -> DailyDrawdownSummary:
    """Return calendar-aligned ``marked_max_drawdown_r`` and ``realized_max_drawdown_r``."""
    if not series:
        raise ResearchError("Cannot compute daily drawdowns on an empty DailyMtmRow series")
    return DailyDrawdownSummary(
        marked_max_drawdown_r=max((row.drawdown_r for row in series), default=ZERO),
        realized_max_drawdown_r=max((row.realized_drawdown_r for row in series), default=ZERO),
    )


@exact
def compute_paired_daily_mtm_diff(
    treatment_series: Sequence[DailyMtmRow],
    comparator_series: Sequence[DailyMtmRow],
) -> tuple[tuple[int, Decimal, Decimal], ...]:
    """Compute paired daily MTM differences ``(day_index, delta_r_diff, return_diff)``.

    Requires exact 1:1 UTC calendar alignment between treatment and matched comparator.
    """
    if len(treatment_series) != len(comparator_series):
        raise ResearchError("Treatment and comparator daily MTM grids have different lengths")
    paired: list[tuple[int, Decimal, Decimal]] = []
    for tr, co in zip(treatment_series, comparator_series, strict=True):
        if tr.day_index != co.day_index or tr.day_start_ms != co.day_start_ms:
            raise ResearchError(
                f"Daily MTM calendar mismatch: {tr.day_index} vs {co.day_index}"
            )
        paired.append(
            (
                tr.day_index,
                tr.daily_delta_r - co.daily_delta_r,
                tr.daily_return - co.daily_return,
            )
        )
    return tuple(paired)


def canonical_daily_returns_sha256(series: Sequence[DailyMtmRow]) -> str:
    """Compute FLOW V2 canonical SHA-256 over ascending ``[day_start_ms, net_r_decimal_string]``.

    Uses ``canonical_decimal_str`` (matching ``FLOW`` V2 ``_canonical_decimal_str`` byte-for-byte:
    no scientific notation, no trailing fractional zeros, exact ``"0"`` for zero) and UTF-8 compact
    JSON encoding over ``daily_delta_r`` in ``NET_R_CHANGE_FIXED_INITIAL_RISK`` units.
    """
    ordered = sorted(series, key=lambda row: row.day_start_ms)
    records = [[row.day_start_ms, canonical_decimal_str(row.daily_delta_r)] for row in ordered]
    encoded = json.dumps(
        records, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Deterministic Aligned Calendar-Block Bootstrap (5d / 14d / 21d / 28d)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BlockBootstrapResult:
    """Deterministic aligned non-overlapping calendar-block bootstrap inference summary."""

    block_days: int
    n_days: int
    n_full_blocks: int
    remainder_days: int
    remainder_pool_blocks: int
    resamples: int
    seed: int
    observed_mean_r: Decimal
    observed_cum_r: Decimal
    bootstrap_mean_r: Decimal
    bootstrap_se_r: Decimal
    ci80_low_r: Decimal
    ci80_high_r: Decimal
    ci95_low_r: Decimal
    ci95_high_r: Decimal
    p_value_one_sided_gt_zero: Decimal


def _build_aligned_block_draws(
    *,
    n_days: int,
    block_days: int,
    resamples: int,
    seed: int,
) -> tuple[int, int, int, tuple[tuple[tuple[int, ...], int | None], ...]]:
    """Construct deterministic aligned non-overlapping block draw indices of exact length ``n_days``.

    Calendar decomposition ``n_days = n_full * block_days + remainder_days`` (aligned at day 0):
    - Exact multiples (e.g., ``546 = 39*14``, ``26*21``): draw ``n_full`` full blocks with
      replacement from ``0 .. n_full - 1``.
    - Non-zero remainder (e.g., ``546 = 109*5 + 1``, ``19*28 + 14``): draw ``n_full`` full
      blocks with replacement from ``0 .. n_full - 1``, plus 1 remainder segment of length
      ``remainder_days`` independently from the ``n_days // remainder_days`` aligned segments
      of length ``remainder_days`` (e.g., 546 aligned ``1d`` segments for ``5d``; 39 aligned
      ``14d`` blocks for ``28d``), guaranteeing every replicate has exact length ``n_days``.
    """
    if type(n_days) is not int or n_days < 2:
        raise ResearchError("Block bootstrap requires at least 2 calendar days")
    if type(block_days) is not int or block_days < 1 or block_days > n_days:
        raise ResearchError(f"Invalid block_days={block_days!r} for n_days={n_days}")
    if type(resamples) is not int or resamples < 1:
        raise ResearchError("resamples must be a positive integer")
    if type(seed) is not int:
        raise ResearchError("seed must be an integer")

    n_full, rem = divmod(n_days, block_days)
    n_rem = (n_days // rem) if rem > 0 else 0
    if rem > 0 and n_days % rem != 0:
        raise ResearchError(
            f"Remainder length {rem} for block_days={block_days} does not evenly partition "
            f"n_days={n_days} into aligned remainder segments"
        )

    rng = Random(seed)
    draws: list[tuple[tuple[int, ...], int | None]] = []
    for _ in range(resamples):
        full_idx = tuple(rng.randrange(n_full) for _ in range(n_full))
        rem_idx = rng.randrange(n_rem) if rem > 0 else None
        draws.append((full_idx, rem_idx))
    return n_full, rem, n_rem, tuple(draws)


@exact
def _evaluate_block_bootstrap_from_draws(
    values: Sequence[Decimal],
    *,
    block_days: int,
    n_full: int,
    rem: int,
    n_rem: int,
    draws: Sequence[tuple[tuple[int, ...], int | None]],
    seed: int,
) -> BlockBootstrapResult:
    """Evaluate exact Decimal bootstrap SE, percentile CIs, and centered-null ``+1`` p-value."""
    sample = tuple(decimal(v) for v in values)
    n_days = len(sample)
    n_days_d = D(n_days)
    observed_cum = sum(sample, ZERO)
    observed_mean = observed_cum / n_days_d

    full_sums = tuple(
        sum(sample[k * block_days : (k + 1) * block_days], ZERO) for k in range(n_full)
    )
    rem_sums = (
        tuple(sum(sample[j * rem : (j + 1) * rem], ZERO) for j in range(n_rem))
        if rem > 0
        else ()
    )

    centered = tuple(v - observed_mean for v in sample)
    centered_full_sums = tuple(
        sum(centered[k * block_days : (k + 1) * block_days], ZERO) for k in range(n_full)
    )
    centered_rem_sums = (
        tuple(sum(centered[j * rem : (j + 1) * rem], ZERO) for j in range(n_rem))
        if rem > 0
        else ()
    )

    boot_means: list[Decimal] = []
    exceed_count = 0
    for full_idx, rem_idx in draws:
        rep_sum = sum((full_sums[i] for i in full_idx), ZERO)
        null_sum = sum((centered_full_sums[i] for i in full_idx), ZERO)
        if rem_idx is not None:
            rep_sum += rem_sums[rem_idx]
            null_sum += centered_rem_sums[rem_idx]
        rep_mean = rep_sum / n_days_d
        null_mean = null_sum / n_days_d
        boot_means.append(rep_mean)
        if null_mean >= observed_mean:
            exceed_count += 1

    resamples = len(draws)
    boot_mean = sum(boot_means, ZERO) / D(resamples)
    if resamples > 1:
        boot_var = sum((m - boot_mean) ** 2 for m in boot_means) / D(resamples - 1)
        boot_se = boot_var.sqrt()
    else:
        boot_se = ZERO

    sorted_means = sorted(boot_means)
    ci80_low = percentile(sorted_means, D("0.10"))
    ci80_high = percentile(sorted_means, D("0.90"))
    ci95_low = percentile(sorted_means, D("0.025"))
    ci95_high = percentile(sorted_means, D("0.975"))
    assert ci80_low is not None and ci80_high is not None
    assert ci95_low is not None and ci95_high is not None
    p_value = D(1 + exceed_count) / D(resamples + 1)

    return BlockBootstrapResult(
        block_days=block_days,
        n_days=n_days,
        n_full_blocks=n_full,
        remainder_days=rem,
        remainder_pool_blocks=n_rem,
        resamples=resamples,
        seed=seed,
        observed_mean_r=observed_mean,
        observed_cum_r=observed_cum,
        bootstrap_mean_r=boot_mean,
        bootstrap_se_r=boot_se,
        ci80_low_r=ci80_low,
        ci80_high_r=ci80_high,
        ci95_low_r=ci95_low,
        ci95_high_r=ci95_high,
        p_value_one_sided_gt_zero=p_value,
    )


@exact
def aligned_block_bootstrap(
    values: Sequence[Decimal],
    *,
    block_days: int = CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS,
    resamples: int = CROWDING_BOOTSTRAP_RESAMPLES,
    seed: int = CROWDING_BOOTSTRAP_SEED,
) -> BlockBootstrapResult:
    """Run deterministic aligned non-overlapping block bootstrap on a daily net-R series."""
    sample = tuple(decimal(v) for v in values)
    n_full, rem, n_rem, draws = _build_aligned_block_draws(
        n_days=len(sample),
        block_days=block_days,
        resamples=resamples,
        seed=seed,
    )
    return _evaluate_block_bootstrap_from_draws(
        sample,
        block_days=block_days,
        n_full=n_full,
        rem=rem,
        n_rem=n_rem,
        draws=draws,
        seed=seed,
    )


def count_active_calendar_blocks(
    series_collection: Sequence[Sequence[DailyMtmRow]],
    *,
    block_days: int = CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS,
) -> tuple[int, int]:
    """Return ``(total_full_blocks, active_full_blocks)`` across one or more aligned MTM series.

    A block is counted as active strictly from explicit position or booked-event occupancy
    (``had_position``, ``had_booked_event``, or ``open_positions_at_close > 0``) rather than
    inferring activity solely from nonzero daily returns (``CROWD-F03``).
    """
    if not series_collection or not series_collection[0]:
        raise ResearchError("At least one non-empty DailyMtmRow series is required")
    n_days = len(series_collection[0])
    if type(block_days) is not int or block_days < 1 or block_days > n_days:
        raise ResearchError(f"Invalid block_days={block_days!r} for n_days={n_days}")
    for series in series_collection[1:]:
        if len(series) != n_days:
            raise ResearchError("All MTM series must share identical calendar length")
    n_full = n_days // block_days
    active_days = [False] * n_days
    for series in series_collection:
        for idx, row in enumerate(series):
            if row.had_position or row.had_booked_event or row.open_positions_at_close > 0:
                active_days[idx] = True
    active_blocks = sum(
        1
        for blk in range(n_full)
        if any(active_days[blk * block_days : (blk + 1) * block_days])
    )
    return n_full, active_blocks


@exact
def paired_aligned_block_bootstrap(
    treatment_series: Sequence[DailyMtmRow],
    comparator_series: Sequence[DailyMtmRow],
    *,
    block_days_list: Sequence[int] = CROWDING_BOOTSTRAP_BLOCK_DAYS,
    resamples: int = CROWDING_BOOTSTRAP_RESAMPLES,
    seed: int = CROWDING_BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Run shared-draw aligned calendar-block bootstrap across ``5d/14d/21d/28d`` horizons.

    Reuses the exact same draw indices across treatment, matched comparator, paired daily
    net-R difference ``d_t = r_TREAT(t) - r_CTRL(t)``, and their centered-null distributions.
    """
    paired_rows = compute_paired_daily_mtm_diff(treatment_series, comparator_series)
    treat_r = tuple(row.daily_delta_r for row in treatment_series)
    ctrl_r = tuple(row.daily_delta_r for row in comparator_series)
    diff_r = tuple(d_r for _, d_r, _ in paired_rows)
    n_days = len(treat_r)

    by_block: dict[str, dict[str, BlockBootstrapResult]] = {}
    for blk in block_days_list:
        n_full, rem, n_rem, draws = _build_aligned_block_draws(
            n_days=n_days,
            block_days=blk,
            resamples=resamples,
            seed=seed,
        )
        by_block[f"{blk}d"] = {
            "treatment": _evaluate_block_bootstrap_from_draws(
                treat_r,
                block_days=blk,
                n_full=n_full,
                rem=rem,
                n_rem=n_rem,
                draws=draws,
                seed=seed,
            ),
            "comparator": _evaluate_block_bootstrap_from_draws(
                ctrl_r,
                block_days=blk,
                n_full=n_full,
                rem=rem,
                n_rem=n_rem,
                draws=draws,
                seed=seed,
            ),
            "paired_diff": _evaluate_block_bootstrap_from_draws(
                diff_r,
                block_days=blk,
                n_full=n_full,
                rem=rem,
                n_rem=n_rem,
                draws=draws,
                seed=seed,
            ),
        }

    total_14d_blocks: int | None = None
    active_14d_blocks: int | None = None
    if n_days >= CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS:
        total_14d_blocks, active_14d_blocks = count_active_calendar_blocks(
            (treatment_series, comparator_series),
            block_days=CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS,
        )

    return {
        "n_days": n_days,
        "seed": seed,
        "resamples": resamples,
        "primary_block_days": CROWDING_BOOTSTRAP_PRIMARY_BLOCK_DAYS,
        "total_14d_blocks": total_14d_blocks,
        "active_14d_blocks": active_14d_blocks,
        "by_block": by_block,
    }


# ---------------------------------------------------------------------------
# FLOW-Standardized daily_marked_sharpe_summary.json Builder & Template
# ---------------------------------------------------------------------------


def _fmt_decimal_or_none(value: Decimal | None) -> str | None:
    return canonical_decimal_str(value)


def daily_marked_sharpe_summary_template(
    *,
    config: CrowdingExhaustionSimConfig | None = None,
    outer_window: Window | None = None,
    entry_window: Window | None = None,
    study_id: str = "CROWDING_EXHAUSTION_SWING_REV_V1_STAGE2A",
    partition: str = "OOS_CONTIGUOUS",
    cost_basis: str = DEFAULT_COST_BASIS,
    trial_number: int | None = None,
    m_global_after: int | None = None,
) -> dict[str, Any]:
    """Emit FLOW-V2-aligned prospective schema template with ``null`` placeholders and reasons."""
    cfg = config or CrowdingExhaustionSimConfig()
    ctrl_cfg = build_matched_comparator_config(cfg)
    plan = crowding_contiguous_plan(max_hold_hours=cfg.max_hold_hours)
    win_outer = outer_window or plan.oos_outer_window
    win_entry = entry_window or plan.oos_entry_window
    admitted_days = (win_outer.end_ms - win_outer.start_ms) // DAY

    pending_reason = "NOT_EXECUTED_PROSPECTIVE_TEMPLATE"
    return {
        "schema_version": DAILY_MARKED_SHARPE_SCHEMA_VERSION,
        "trial_number": trial_number,
        "m_global_after": m_global_after,
        "study_id": study_id,
        "strategy_id": cfg.strategy_id,
        "spec_hash": build_crowding_sim_spec(cfg).spec_hash,
        "signal_spec_hash": cfg.signal_spec_hash,
        "matched_comparator_spec_hash": build_crowding_sim_spec(ctrl_cfg).spec_hash,
        "matched_comparator_signal_spec_hash": ctrl_cfg.signal_spec_hash,
        "partition": partition,
        "window_start_ms": win_outer.start_ms,
        "window_end_ms": win_outer.end_ms,
        "entry_window_start_ms": win_entry.start_ms,
        "entry_window_end_ms": win_entry.end_ms,
        "return_basis": DAILY_RETURN_BASIS,
        "initial_equity_r": "100",
        "unit_risk_r": "1",
        "daily_return_units": DAILY_RETURN_UNITS,
        "cost_basis": cost_basis,
        "admitted_utc_days": admitted_days,
        "nonzero_mtm_days": None,
        "bartlett_n_eff_days": None,
        "unannualized_daily_sharpe": None,
        "annualized_mtm_sharpe_sqrt365": None,
        "skewness": None,
        "non_excess_kurtosis": None,
        "psr_vs_zero": None,
        "marked_max_drawdown_r": None,
        "realized_max_drawdown_r": None,
        "compatible_prior_summaries_count": 0,
        "dsr_status": DSR_STATUS_UNAVAILABLE,
        "dsr_value": None,
        "metric_unavailable_reasons": {
            "nonzero_mtm_days": pending_reason,
            "bartlett_n_eff_days": pending_reason,
            "unannualized_daily_sharpe": pending_reason,
            "annualized_mtm_sharpe_sqrt365": pending_reason,
            "skewness": pending_reason,
            "non_excess_kurtosis": pending_reason,
            "psr_vs_zero": pending_reason,
            "marked_max_drawdown_r": pending_reason,
            "realized_max_drawdown_r": pending_reason,
            "dsr_value": DSR_STATUS_UNAVAILABLE,
            "daily_returns_r_sha256": pending_reason,
        },
        "daily_returns_r_sha256": None,
    }


@exact
def build_daily_marked_sharpe_summary(
    series: Sequence[DailyMtmRow],
    *,
    config: CrowdingExhaustionSimConfig | None = None,
    outer_window: Window,
    entry_window: Window,
    study_id: str = "CROWDING_EXHAUSTION_SWING_REV_V1_STAGE2A",
    partition: str = "OOS_CONTIGUOUS",
    cost_basis: str = DEFAULT_COST_BASIS,
    trial_number: int | None = None,
    m_global_after: int | None = None,
    initial_equity_r: Decimal = D("100"),
    compatible_prior_daily_sharpes: Sequence[Decimal | None] = (),
) -> dict[str, Any]:
    """Compute FLOW-V2-standardized ``daily_marked_sharpe_summary.json`` payload from daily MTM.

    Serializes defined metrics as exact Decimal strings, counts/timestamps as integers, and
    undefined metrics as ``None`` (JSON ``null``) paired with explicit reason entries in
    ``metric_unavailable_reasons`` (zero numeric ``0`` placeholders).
    """
    if not series:
        raise ResearchError("Cannot build daily marked Sharpe summary from an empty MTM series")
    cfg = config or CrowdingExhaustionSimConfig()
    ctrl_cfg = build_matched_comparator_config(cfg)
    ordered = tuple(sorted(series, key=lambda row: row.day_start_ms))
    returns_r = tuple(row.daily_delta_r for row in ordered)
    day_indices = tuple(row.day_index for row in ordered)

    profile = sharpe_profile(returns_r, day_indices=day_indices)
    dd_summary = compute_daily_drawdowns_r(ordered)
    activity = summarize_daily_activity(ordered)
    nonzero_days = activity.nonzero_mtm_days

    unann_sr: Decimal | None = profile["sharpe"]
    ann_sr: Decimal | None = None if unann_sr is None else unann_sr * D(365).sqrt()
    n_eff: Decimal | None = profile["n_eff_days"]
    skew: Decimal | None = profile["skewness"]
    kurt: Decimal | None = profile["kurtosis"]

    psr_payload = deflated_sharpe_ratio(profile, (), 1)
    psr_vs_zero: Decimal | None = psr_payload["value"]

    valid_prior = tuple(decimal(s) for s in compatible_prior_daily_sharpes if s is not None)
    compatible_count = len(valid_prior)
    dsr_value: Decimal | None = None
    dsr_status = DSR_STATUS_UNAVAILABLE
    if compatible_count >= 2 and m_global_after is not None and m_global_after >= 2:
        dsr_payload = deflated_sharpe_ratio(profile, valid_prior, m_global_after)
        dsr_value = dsr_payload["value"]
        if dsr_value is not None:
            dsr_status = DSR_STATUS_COMPUTED

    reasons: dict[str, str] = {}
    if len(ordered) < 2:
        base_undef = "INSUFFICIENT_OBSERVATIONS"
    elif unann_sr is None:
        base_undef = "ZERO_VARIANCE_DAILY_RETURNS"
    else:
        base_undef = "UNDEFINED_MOMENT"

    if n_eff is None:
        reasons["bartlett_n_eff_days"] = base_undef
    if unann_sr is None:
        reasons["unannualized_daily_sharpe"] = base_undef
    if ann_sr is None:
        reasons["annualized_mtm_sharpe_sqrt365"] = base_undef
    if skew is None:
        reasons["skewness"] = base_undef
    if kurt is None:
        reasons["non_excess_kurtosis"] = base_undef
    if psr_vs_zero is None:
        if unann_sr is None:
            reasons["psr_vs_zero"] = base_undef
        elif n_eff is None or n_eff < D(3):
            reasons["psr_vs_zero"] = "INSUFFICIENT_BARTLETT_N_EFF_DAYS"
        else:
            reasons["psr_vs_zero"] = "NON_POSITIVE_PSR_VARIANCE"
    if dsr_value is None:
        if compatible_count < 2:
            reasons["dsr_value"] = DSR_STATUS_UNAVAILABLE
        elif m_global_after is None or m_global_after < 2:
            reasons["dsr_value"] = "MISSING_M_GLOBAL_AFTER_FOR_DSR"
        else:
            reasons["dsr_value"] = reasons.get("psr_vs_zero", "UNDEFINED_DSR_STATISTIC")

    return {
        "schema_version": DAILY_MARKED_SHARPE_SCHEMA_VERSION,
        "trial_number": trial_number,
        "m_global_after": m_global_after,
        "study_id": study_id,
        "strategy_id": cfg.strategy_id,
        "spec_hash": build_crowding_sim_spec(cfg).spec_hash,
        "signal_spec_hash": cfg.signal_spec_hash,
        "matched_comparator_spec_hash": build_crowding_sim_spec(ctrl_cfg).spec_hash,
        "matched_comparator_signal_spec_hash": ctrl_cfg.signal_spec_hash,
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
        "admitted_utc_days": len(ordered),
        "nonzero_mtm_days": nonzero_days,
        "active_position_days": activity.active_position_days,
        "open_at_close_days": activity.open_at_close_days,
        "active_event_days": activity.active_event_days,
        "active_position_or_event_days": activity.active_position_or_event_days,
        "bartlett_n_eff_days": _fmt_decimal_or_none(n_eff),
        "unannualized_daily_sharpe": _fmt_decimal_or_none(unann_sr),
        "annualized_mtm_sharpe_sqrt365": _fmt_decimal_or_none(ann_sr),
        "skewness": _fmt_decimal_or_none(skew),
        "non_excess_kurtosis": _fmt_decimal_or_none(kurt),
        "psr_vs_zero": _fmt_decimal_or_none(psr_vs_zero),
        "marked_max_drawdown_r": canonical_decimal_str(dd_summary.marked_max_drawdown_r),
        "realized_max_drawdown_r": canonical_decimal_str(dd_summary.realized_max_drawdown_r),
        "compatible_prior_summaries_count": compatible_count,
        "dsr_status": dsr_status,
        "dsr_value": _fmt_decimal_or_none(dsr_value),
        "metric_unavailable_reasons": reasons,
        "daily_returns_r_sha256": canonical_daily_returns_sha256(ordered),
    }


# ---------------------------------------------------------------------------
# Outcome-Free Expected-Grid Completeness & Funding Cadence Audit (SCI05-F04)
# ---------------------------------------------------------------------------


def _audit_kline_grid_window(
    rows: Sequence[tuple[int, int, int, str | None, str | None]],
    *,
    width_ms: int,
    window: Window,
    check_flow_columns: bool,
) -> dict[str, Any]:
    """Reconcile observed kline timestamps against exact expected chronological grid."""
    if window.start_ms % width_ms != 0 or window.end_ms % width_ms != 0:
        raise ResearchError("Audit window must align to frame width")
    expected_bars = (window.end_ms - window.start_ms) // width_ms
    observed_aligned_opens: set[int] = set()
    valid_flow_opens: set[int] = set()
    duplicate_opens = 0
    unaligned_rows = 0
    bad_avail_rows = 0

    for open_ms, close_ms, avail_ms, qv_raw, tbqv_raw in rows:
        if open_ms < window.start_ms or open_ms >= window.end_ms:
            continue
        if open_ms % width_ms != 0 or close_ms - open_ms != width_ms:
            unaligned_rows += 1
            continue
        if avail_ms != close_ms:
            bad_avail_rows += 1
        if open_ms in observed_aligned_opens:
            duplicate_opens += 1
        else:
            observed_aligned_opens.add(open_ms)
        if check_flow_columns and qv_raw is not None and tbqv_raw is not None:
            qv = D(qv_raw)
            tbqv = D(tbqv_raw)
            if qv > ZERO and ZERO <= tbqv <= qv:
                valid_flow_opens.add(open_ms)

    observed_bars = len(observed_aligned_opens)
    missing_bars = expected_bars - observed_bars
    missing_sample_ms: list[int] = []
    max_gap_run = 0
    if missing_bars > 0:
        cur_run = 0
        for step in range(expected_bars):
            ts = window.start_ms + step * width_ms
            if ts not in observed_aligned_opens:
                cur_run += 1
                if cur_run > max_gap_run:
                    max_gap_run = cur_run
                if len(missing_sample_ms) < 10:
                    missing_sample_ms.append(ts)
            else:
                cur_run = 0

    grid_comp = D(observed_bars) / D(expected_bars) if expected_bars > 0 else ZERO
    out: dict[str, Any] = {
        "window_ms": [window.start_ms, window.end_ms],
        "expected_bars": expected_bars,
        "observed_bars": observed_bars,
        "missing_bars": missing_bars,
        "max_consecutive_missing_bars": max_gap_run,
        "duplicate_open_ms_count": duplicate_opens,
        "unaligned_rows": unaligned_rows,
        "availability_mismatch_rows": bad_avail_rows,
        "expected_grid_completeness": str(grid_comp.quantize(D("0.000001"))),
        "missing_sample_open_ms": missing_sample_ms,
    }
    if check_flow_columns:
        valid_flow_bars = len(valid_flow_opens)
        flow_comp = D(valid_flow_bars) / D(expected_bars) if expected_bars > 0 else ZERO
        out["valid_flow_bars"] = valid_flow_bars
        out["expected_grid_flow_completeness"] = str(flow_comp.quantize(D("0.000001")))
    return out


def _audit_funding_grid_window(
    rows: Sequence[tuple[int, int, int | None, int]],
    *,
    window: Window,
) -> dict[str, Any]:
    """Reconcile archived funding rows against expected 8h settlement grid & offset continuity."""
    width = CR_FUNDING_INTERVAL_8H_MS
    if window.start_ms % width != 0 or window.end_ms % width != 0:
        raise ResearchError("Funding audit window must align to 8h boundaries")
    expected_slots = (window.end_ms - window.start_ms) // width
    half_width = width // 2

    # Map each funding row whose nearest 8h slot lies in [window.start_ms, window.end_ms).
    in_window: list[tuple[int, int, int | None, int]] = []
    slot_counts: dict[int, int] = defaultdict(int)
    offsets: list[int] = []
    non_zero_offset_samples: list[dict[str, int]] = []
    interval_hist: dict[str, int] = defaultdict(int)
    mark_non_null = 0
    avail_mismatch = 0
    exact_5m_boundary_matches = 0

    for f_ms, a_ms, interval_h, has_mark in rows:
        nearest_slot = ((f_ms + half_width) // width) * width
        if nearest_slot < window.start_ms or nearest_slot >= window.end_ms:
            continue
        in_window.append((f_ms, a_ms, interval_h, has_mark))
        slot_counts[nearest_slot] += 1
        off = f_ms - nearest_slot
        offsets.append(off)
        if off != 0 and len(non_zero_offset_samples) < 10:
            non_zero_offset_samples.append(
                {"funding_time_ms": f_ms, "nearest_8h_ms": nearest_slot, "offset_ms": off}
            )
        if f_ms % WIDTH_5M == 0:
            exact_5m_boundary_matches += 1
        if a_ms != f_ms:
            avail_mismatch += 1
        if has_mark:
            mark_non_null += 1
        interval_hist[str(interval_h) if interval_h is not None else "NULL"] += 1

    # Cadence continuity audit via quant_research.funding.Cadence
    cadence = Cadence()
    cadence_missing_total = 0
    non_monotonic_count = 0
    prev_ms: int | None = None
    min_delta_ms: int | None = None
    max_delta_ms: int | None = None
    for f_ms, _, interval_h, _ in in_window:
        if prev_ms is not None:
            delta = f_ms - prev_ms
            if delta <= 0:
                non_monotonic_count += 1
            if min_delta_ms is None or delta < min_delta_ms:
                min_delta_ms = delta
            if max_delta_ms is None or delta > max_delta_ms:
                max_delta_ms = delta
        cadence_missing_total += cadence.observe(f_ms, interval_h)
        prev_ms = f_ms

    observed_unique_slots = len(slot_counts)
    duplicate_slots = sum(1 for c in slot_counts.values() if c > 1)
    missing_slots = expected_slots - observed_unique_slots
    missing_slot_samples: list[int] = []
    if missing_slots > 0:
        for step in range(expected_slots):
            slot_ms = window.start_ms + step * width
            if slot_ms not in slot_counts:
                missing_slot_samples.append(slot_ms)
                if len(missing_slot_samples) >= 10:
                    break

    n_obs = len(in_window)
    exact_zero_offsets = sum(1 for o in offsets if o == 0)
    pos_offsets = sum(1 for o in offsets if o > 0)
    neg_offsets = sum(1 for o in offsets if o < 0)
    non_zero_offsets = n_obs - exact_zero_offsets
    missed_by_exact_5m_lookup = n_obs - exact_5m_boundary_matches
    grid_comp = D(observed_unique_slots) / D(expected_slots) if expected_slots > 0 else ZERO
    mark_null_count = n_obs - mark_non_null
    mark_null_rate = D(mark_null_count) / D(n_obs) if n_obs > 0 else ZERO

    return {
        "window_ms": [window.start_ms, window.end_ms],
        "expected_8h_slots": expected_slots,
        "observed_rows": n_obs,
        "observed_unique_8h_slots": observed_unique_slots,
        "missing_8h_slots": missing_slots,
        "duplicate_8h_slots": duplicate_slots,
        "expected_grid_completeness": str(grid_comp.quantize(D("0.000001"))),
        "cadence_missing_events": cadence_missing_total,
        "non_monotonic_rows": non_monotonic_count,
        "availability_mismatch_rows": avail_mismatch,
        "min_delta_ms": min_delta_ms,
        "max_delta_ms": max_delta_ms,
        "interval_hours_histogram": dict(sorted(interval_hist.items())),
        "offset_ms_summary": {
            "exact_zero_count": exact_zero_offsets,
            "positive_offset_count": pos_offsets,
            "negative_offset_count": neg_offsets,
            "non_zero_offset_count": non_zero_offsets,
            "min_offset_ms": min(offsets) if offsets else None,
            "max_offset_ms": max(offsets) if offsets else None,
            "max_abs_offset_ms": max((abs(o) for o in offsets), default=None),
            "missed_by_exact_5m_boundary_lookup": missed_by_exact_5m_lookup,
            "samples": non_zero_offset_samples,
        },
        "mark_price_non_null_count": mark_non_null,
        "mark_price_null_count": mark_null_count,
        "mark_price_null_rate": str(mark_null_rate.quantize(D("0.000001"))),
        "missing_slot_samples_ms": missing_slot_samples,
    }


@exact
def audit_crowding_expected_grid_and_funding_cadence(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
) -> dict[str, Any]:
    """Run strictly outcome-free expected-grid completeness & funding cadence audit (``SCI05-F04``).

    Reads timestamps, cadence metadata, and volume-field validity ONLY from read-only
    ``dev_research.sqlite`` (``mode=ro&immutable=1``). Zero OHLC prices read, zero funding
    rates read, zero OI rows read, zero forward returns, ``HOLDOUT = LOCKED``.
    """
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)
    plan = crowding_contiguous_plan()
    windows: dict[str, Window] = {
        "WARMUP_TO_HOLDOUT": Window(WARMUP_START_MS, HOLDOUT_START_MS),
        "DEV_OUTER": plan.dev_outer_window,
        "OOS_OUTER_546D": plan.oos_outer_window,
        "OOS_ENTRY_120H_536D": plan.oos_entry_window,
        "OOS_TERMINAL_RUNOUT_120H_5D": Window(
            plan.oos_entry_window.end_ms, plan.oos_outer_window.end_ms
        ),
    }

    conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    max_observed_kline_open_ms = 0
    max_observed_kline_avail_ms = 0
    max_observed_funding_ms = 0
    klines_by_sym_frame: dict[str, dict[str, list[tuple[int, int, int, str | None, str | None]]]] = {}
    funding_by_sym: dict[str, list[tuple[int, int, int | None, int]]] = {}
    try:
        for sym in FLOW_TREND_UNIVERSE:
            klines_by_sym_frame[sym] = {}
            for frame in ("5m", "4h", "1d"):
                # Strictly NO OHLC price columns selected (open/high/low/close omitted!).
                # Every bar with open_ms < HOLDOUT_START_MS and available_ms <= HOLDOUT_START_MS
                # lies completely within [WARMUP_START_MS, HOLDOUT_START_MS) (zero holdout bars).
                rows = conn.execute(
                    "SELECT open_ms, close_ms, available_ms, quote_volume, taker_buy_quote_volume "
                    "FROM klines WHERE symbol=? AND frame=? "
                    "AND open_ms < ? AND available_ms <= ? ORDER BY open_ms",
                    (sym, frame, HOLDOUT_START_MS, HOLDOUT_START_MS),
                ).fetchall()
                parsed = [
                    (
                        int(r["open_ms"]),
                        int(r["close_ms"]),
                        int(r["available_ms"]),
                        r["quote_volume"],
                        r["taker_buy_quote_volume"],
                    )
                    for r in rows
                ]
                if parsed:
                    max_observed_kline_open_ms = max(max_observed_kline_open_ms, parsed[-1][0])
                    max_observed_kline_avail_ms = max(max_observed_kline_avail_ms, parsed[-1][2])
                klines_by_sym_frame[sym][frame] = parsed

            # Strictly NO funding rate value selected (rate column omitted!).
            f_rows = conn.execute(
                "SELECT funding_time_ms, available_ms, interval_hours, "
                "CASE WHEN mark_price IS NOT NULL THEN 1 ELSE 0 END AS has_mark "
                "FROM funding WHERE symbol=? AND funding_time_ms < ? ORDER BY funding_time_ms",
                (sym, HOLDOUT_START_MS),
            ).fetchall()
            f_parsed = [
                (
                    int(r["funding_time_ms"]),
                    int(r["available_ms"]),
                    None if r["interval_hours"] is None else int(r["interval_hours"]),
                    int(r["has_mark"]),
                )
                for r in f_rows
            ]
            if f_parsed:
                max_observed_funding_ms = max(max_observed_funding_ms, f_parsed[-1][0])
            funding_by_sym[sym] = f_parsed
    finally:
        conn.close()

    if (
        max_observed_kline_open_ms >= HOLDOUT_START_MS
        or max_observed_kline_avail_ms > HOLDOUT_START_MS
        or max_observed_funding_ms >= HOLDOUT_START_MS
    ):
        raise ResearchError("HOLDOUT boundary violated during metadata audit")

    kline_audit: dict[str, Any] = {}
    funding_audit: dict[str, Any] = {}
    all_oos_klines_complete = True
    all_oos_funding_complete = True
    total_non_zero_funding_offsets_oos = 0
    total_missed_by_exact_5m_oos = 0
    total_oos_missing_5m = 0
    total_oos_missing_4h = 0
    total_oos_missing_1d = 0
    total_oos_missing_funding_slots = 0

    for sym in FLOW_TREND_UNIVERSE:
        kline_audit[sym] = {}
        for frame in ("5m", "4h", "1d"):
            width_ms = FRAMES[frame]
            check_flow = frame == "4h"
            frame_report = {
                w_name: _audit_kline_grid_window(
                    klines_by_sym_frame[sym][frame],
                    width_ms=width_ms,
                    window=win,
                    check_flow_columns=check_flow,
                )
                for w_name, win in windows.items()
            }
            kline_audit[sym][frame] = frame_report
            oos_rep = frame_report["OOS_OUTER_546D"]
            if oos_rep["missing_bars"] > 0 or oos_rep["unaligned_rows"] > 0:
                all_oos_klines_complete = False
            if frame == "5m":
                total_oos_missing_5m += oos_rep["missing_bars"]
            elif frame == "4h":
                total_oos_missing_4h += oos_rep["missing_bars"]
            elif frame == "1d":
                total_oos_missing_1d += oos_rep["missing_bars"]

        f_report = {
            w_name: _audit_funding_grid_window(funding_by_sym[sym], window=win)
            for w_name, win in windows.items()
            if (win.end_ms - win.start_ms) % CR_FUNDING_INTERVAL_8H_MS == 0
        }
        funding_audit[sym] = f_report
        oos_f = f_report["OOS_OUTER_546D"]
        if (
            oos_f["missing_8h_slots"] > 0
            or oos_f["cadence_missing_events"] > 0
            or oos_f["non_monotonic_rows"] > 0
        ):
            all_oos_funding_complete = False
        total_oos_missing_funding_slots += oos_f["missing_8h_slots"]
        total_non_zero_funding_offsets_oos += oos_f["offset_ms_summary"]["non_zero_offset_count"]
        total_missed_by_exact_5m_oos += oos_f["offset_ms_summary"][
            "missed_by_exact_5m_boundary_lookup"
        ]

    return {
        "schema_version": CROWDING_AUDIT_SCHEMA_VERSION,
        "audit_reference": "SCI05-F04_EXPECTED_CHRONOLOGICAL_GRID_RECONCILIATION",
        "strategy_id": CROWDING_REV_STRATEGY_ID,
        "locked_signal_spec_hash": CROWDING_REV_LOCKED_SIGNAL_SPEC_HASH,
        "sqlite_path": str(sqlite_path),
        "sqlite_meta": {
            "role": meta.get("role"),
            "end_ms": meta.get("end_ms"),
            "full_archive_manifest_sha256": meta.get("full_archive_manifest_sha256"),
        },
        "governance": {
            "trials_spent": 0,
            "forward_returns_computed": 0,
            "ohlc_price_columns_read": 0,
            "funding_rates_read": 0,
            "oi_rows_read": 0,
            "holdout_locked": True,
            "holdout_start_ms": HOLDOUT_START_MS,
            "holdout_reads": 0,
            "max_observed_kline_open_ms": max_observed_kline_open_ms,
            "max_observed_kline_available_ms": max_observed_kline_avail_ms,
            "max_observed_funding_time_ms": max_observed_funding_ms,
        },
        "oos_summary": {
            "oos_outer_days": 546,
            "oos_entry_days_120h_purge": 536,
            "oos_terminal_runout_days_120h": 5,
            "all_oos_klines_100pct_grid_complete": all_oos_klines_complete,
            "all_oos_funding_100pct_grid_complete": all_oos_funding_complete,
            "total_oos_missing_5m_bars": total_oos_missing_5m,
            "total_oos_missing_4h_bars": total_oos_missing_4h,
            "total_oos_missing_1d_bars": total_oos_missing_1d,
            "total_oos_missing_funding_8h_slots": total_oos_missing_funding_slots,
            "total_oos_funding_nonzero_offset_rows": total_non_zero_funding_offsets_oos,
            "total_oos_funding_missed_by_exact_5m_lookup": total_missed_by_exact_5m_oos,
        },
        "klines_by_symbol": kline_audit,
        "funding_by_symbol": funding_audit,
    }
