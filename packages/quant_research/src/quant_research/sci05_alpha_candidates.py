"""QUANT v1.5 — SCI-05 Multi-Mechanism Alpha Candidates & 0-Trial Pre-Cut L1 Scanner.

Strictly offline engineering and outcome-blind pre-cut L1 feasibility screening:
- ``trials_spent = 0`` (``DSR_INCREMENT = 0``)
- ``forward_returns_computed = 0`` (zero future price/return/PnL computation)
- ``HOLDOUT = LOCKED`` (``holdout_reads = 0``, ``oi_rows_read = 0``)
- Read-only SQLite access (``mode=ro&immutable=1``, ``end_ms <= 2026-05-01T00:00:00Z``)

Mechanisms implemented and screened:
1. **``S02-V2`` (``RH1_SWING_SHORT_48H_V2``):**
   Faithful 0-trial L1 audit of the existing V3 States A/B (``ALIGNED_TREND`` /
   ``TREND_PULLBACK_CONTINUATION``) 4H-setup / 1H-pullback-reclaim mechanism
   (``SWING_SHORT_SPEC``, 48h hold cap), reporting both raw structural stops and
   ``[260, 800] bps`` Goldilocks stop-corridor pass rates.
2. **``VOL_COMP_FLOW_RELEASE_V1`` (Candidate A — Volatility-Compression Coil + Flow Breakout):**
   Genuinely distinct low-volatility equilibrium breakout on 4H/1D (``168h`` / 7d cap).
   Requires prior bar ``t-1`` in bottom 35th percentile of trailing 20d (``120`` 4H bars)
   Bollinger Band Width or ATR_14, followed on bar ``t`` by a 20-bar Donchian channel break,
   true-range expansion (``TR >= 1.25 * ATR_14[t-1]``), single-bar taker imbalance impulse
   (``|TBI_4h| >= 0.04``), non-shock Router V3 (exclude State F only), and ``[260, 800] bps``
   stop corridor (``2.5 * ATR_14(4h)``).
3. **``CROWDING_EXHAUSTION_SWING_REV_V1`` (Candidate B — Funding-Skew + Flow Exhaustion Reversal):**
   Genuinely distinct counter-trend swing reversal on 4H/1D (``120h`` / 5d cap).
   Requires prior bar ``t-1`` price overextension (``|close[t-1] - EMA_30(4h)[t-1]| >= 2.0 * ATR_14``),
   adaptive relative funding crowding (trailing 24h mean funding skewed ``>= 0.25 bps/8h``
   toward the crowded side vs trailing 30d rolling median), explicit bar-``t`` order-flow
   exhaustion flip (``TBI_4h`` opposite to stretch with ``|TBI_4h| >= 0.02`` and directional
   close rejection), non-shock Router V3 (exclude State F only), and ``[260, 800] bps``
   stop corridor (``2.5 * ATR_14(4h)``).

Pure Python stdlib + internal ``quant_core`` / ``quant_research`` imports only; exact
``Decimal`` arithmetic under ``@exact``; zero binary float literals.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_research.strategy_lab.multi_horizon_strategies import SWING_SHORT_SPEC, swing_candidate
from quant_research.strategy_lab.regime_router_v2 import Direction
from quant_research.strategy_lab.regime_router_v3 import WARMUP_V3, RegimeStateV3
from quant_core.strategy_contracts import StrategyEvaluationInput

from ._common import FRAMES, HOUR, ZERO, D, ResearchError, exact
from .causal import atr_series, ema
from .costs import BPS
from .data_store import _decode
from .flow_vol_trend import (
    DEFAULT_DEV_SQLITE_PATH,
    FLOW_TREND_UNIVERSE,
    HOLDOUT_START_MS,
    L1_MIN_ACTIVE_14D_BLOCKS,
    L1_MIN_ACTIVE_QUARTERS,
    L1_MIN_ACTIVE_SYMBOLS,
    L1_MIN_FLOW_COMPLETENESS,
    L1_MIN_OPPORTUNITIES_PRAGMATIC,
    STOP_CORRIDOR_MAX_BPS,
    STOP_CORRIDOR_MIN_BPS,
    WARMUP_START_MS,
    WIDTH_4H,
    FlowVolTrendConfig,
    SwingMacroContiguousPlan,
    _check_causal_visibility,
    _is_contiguous_tail,
    _open_readonly_dev_sqlite,
    evaluate_flow_vol_trend_signal,
    evaluate_router_v3_state,
    exact_median,
    swing_macro_contiguous_plan,
    verify_swing_macro_entry_boundary,
)
from .interfaces import StrategySpec
from .metrics import percentile
from .records import Funding, Kline, LookaheadError, MarketSlice
from .validation import guard_research_window

# ---------------------------------------------------------------------------
# Schema, Identity & Locked Constants
# ---------------------------------------------------------------------------

SCI05_SCHEMA_VERSION = "QUANT_RESEARCH_SCI05_ALPHA_L1_V1"

S02_V2_STRATEGY_ID = "RH1_SWING_SHORT_48H_V2"
VOL_COMP_STRATEGY_ID = "VOL_COMP_FLOW_RELEASE_V1"
CROWDING_REV_STRATEGY_ID = "CROWDING_EXHAUSTION_SWING_REV_V1"

WIDTH_1H = FRAMES["1h"]
WIDTH_1D = FRAMES["1d"]
_ZERO_SHA256 = "0" * 64

# S02-V2 constants
S02_V2_MAX_HOLD_HOURS = 48
S02_V2_ADMITTED_STATES: frozenset[RegimeStateV3] = frozenset(
    {RegimeStateV3.ALIGNED_TREND, RegimeStateV3.TREND_PULLBACK_CONTINUATION}
)

# Candidate A: VOL_COMP_FLOW_RELEASE_V1 constants
VC_BB_PERIOD_4H = 20
VC_ATR_PERIOD_4H = 14
VC_COMP_LOOKBACK_4H = 120  # 20d rolling percentile baseline
VC_COMP_QUANTILE = D("0.35")  # bottom 35th percentile vol compression
VC_DONCHIAN_LOOKBACK_4H = 20  # 80h compression box
VC_TR_EXPANSION_MULT = D("1.25")
VC_TBI_4H_THRESHOLD = D("0.04")
VC_STOP_ATR_MULT = D("2.5")
VC_MAX_HOLD_HOURS = 168  # 7d

# Candidate B: CROWDING_EXHAUSTION_SWING_REV_V1 constants
CR_EMA_PERIOD_4H = 30  # 5d trend anchor
CR_ATR_PERIOD_4H = 14
CR_STRETCH_ATR_MULT = D("2.0")
CR_FUNDING_SHORT_SETTLES = 3  # 24h trailing funding mean
CR_FUNDING_BASELINE_SETTLES = 90  # 30d trailing rolling median
CR_FUNDING_SKEW_MIN_BPS = D("0.25")  # 0.25 bps/8h relative crowding skew
CR_TBI_4H_FLIP_THRESHOLD = D("0.02")
CR_STOP_ATR_MULT = D("2.5")
CR_MAX_HOLD_HOURS = 120  # 5d


# ---------------------------------------------------------------------------
# Pure Causal Feature Helpers (Exact Decimal)
# ---------------------------------------------------------------------------


@exact
def compute_tbi_4h(bar: Kline) -> Decimal:
    """Single finalized 4h bar taker-buy quote imbalance ``tbqv / qv - 0.50``."""
    if bar.quote_volume is None or bar.taker_buy_quote_volume is None:
        raise ResearchError("Missing quote_volume or taker_buy_quote_volume")
    if bar.quote_volume <= ZERO or bar.taker_buy_quote_volume < ZERO:
        raise ResearchError("Non-positive quote_volume or negative taker_buy_quote_volume")
    if bar.taker_buy_quote_volume > bar.quote_volume:
        raise ResearchError("taker_buy_quote_volume exceeds quote_volume")
    return bar.taker_buy_quote_volume / bar.quote_volume - D("0.50")


@exact
def compute_true_range(prev_bar: Kline, curr_bar: Kline) -> Decimal:
    """Exact True Range of ``curr_bar`` relative to ``prev_bar.close``."""
    return max(
        curr_bar.high - curr_bar.low,
        abs(curr_bar.high - prev_bar.close),
        abs(curr_bar.low - prev_bar.close),
    )


@exact
def compute_bb_width_series(closes: Sequence[Decimal], period: int) -> tuple[Decimal, ...]:
    """Causal Bollinger Band Width ``(4 * std_p) / mean_p`` aligned to ``closes`` tail."""
    if period < 2 or len(closes) < period:
        raise ResearchError("Insufficient closes for Bollinger Band Width")
    out: list[Decimal] = []
    n_p = D(period)
    for idx in range(period - 1, len(closes)):
        win = closes[idx - period + 1 : idx + 1]
        mean_v = sum(win, ZERO) / n_p
        if mean_v <= ZERO:
            raise ResearchError("Non-positive mean price in BBW")
        var = sum(((x - mean_v) ** 2 for x in win), ZERO) / n_p
        std_v = var.sqrt() if var > ZERO else ZERO
        out.append((D(4) * std_v) / mean_v)
    return tuple(out)


def _check_funding_causal_visibility(funding_rows: Sequence[Funding], decision_ms: int) -> None:
    for row in funding_rows:
        if row.available_ms > decision_ms or row.funding_time_ms > decision_ms:
            raise LookaheadError(
                f"Funding at {row.funding_time_ms} (avail {row.available_ms}) exceeds cutoff {decision_ms}"
            )


# ---------------------------------------------------------------------------
# Candidate 0: S02-V2 (RH1_SWING_SHORT_48H_V2) Config, Spec & Causal Evaluator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class S02V2AuditConfig:
    """Locked configuration for 0-trial L1 feasibility audit of S02-V2 (RH1 Swing Short 48h)."""

    max_hold_hours: int = S02_V2_MAX_HOLD_HOURS
    stop_corridor_min_bps: Decimal = STOP_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = STOP_CORRIDOR_MAX_BPS
    enforce_stop_corridor: bool = False
    indicator_window_1d: int = WARMUP_V3
    indicator_window_4h: int = WARMUP_V3

    def __post_init__(self) -> None:
        if self.max_hold_hours <= 0:
            raise ResearchError("max_hold_hours must be positive")
        if not (ZERO < self.stop_corridor_min_bps < self.stop_corridor_max_bps):
            raise ResearchError("Invalid stop corridor bps bounds")
        if self.indicator_window_1d < WARMUP_V3 or self.indicator_window_4h < WARMUP_V3:
            raise ResearchError("1d and 4h windows must be >= WARMUP_V3 (64)")

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR


def build_s02_v2_spec(config: S02V2AuditConfig | None = None) -> StrategySpec:
    """Build immutable StrategySpec for S02-V2 (RH1_SWING_SHORT_48H_V2)."""
    cfg = config or S02V2AuditConfig()
    return StrategySpec(
        strategy_id=S02_V2_STRATEGY_ID,
        version="2",
        regime="ROUTER_V3_STATES_A_AND_B_ONLY",
        factors=("SWING_4H_SETUP_1H_PULLBACK_RECLAIM_V1",),
        entry="RH1_SWING_SHORT_48H_V2_ENTRY",
        exit="SWING_SHORT_STAGED_48H_V1",
        parameters={
            "max_hold_hours": cfg.max_hold_hours,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "enforce_stop_corridor": cfg.enforce_stop_corridor,
            "indicator_window_1d": cfg.indicator_window_1d,
            "indicator_window_4h": cfg.indicator_window_4h,
        },
        warmup_bars={
            "1d": cfg.indicator_window_1d,
            "4h": cfg.indicator_window_4h,
            "1h": 4,
        },
    )


@dataclass(frozen=True, slots=True)
class CandidateSignalEvaluation:
    """Uniform deterministic causal signal evaluation record for SCI-05 L1 screening."""

    strategy_id: str
    symbol: str
    decision_ms: int
    eligible: bool
    direction: str | None
    reasons: tuple[str, ...]
    router_v3_state: str
    close_price: Decimal | None = None
    d_stop_price: Decimal | None = None
    d_stop_bps: Decimal | None = None
    passed_core_rules_before_corridor: bool = False
    passed_stop_corridor: bool = False


@exact
def evaluate_s02_v2_signal(
    market: MarketSlice,
    *,
    config: S02V2AuditConfig | None = None,
) -> CandidateSignalEvaluation:
    """Evaluate S02-V2 (V3 States A/B + 4H/1H swing_candidate) causally on finalized 1h close."""
    cfg = config or S02V2AuditConfig()
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_1H != 0:
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("UNALIGNED_1H_DECISION_MS",),
            router_v3_state="NOT_EVALUATED",
        )

    bars_1d = market.bars.get("1d", ())
    bars_4h = market.bars.get("4h", ())
    bars_1h = market.bars.get("1h", ())
    _check_causal_visibility(bars_1d, decision_ms)
    _check_causal_visibility(bars_4h, decision_ms)
    _check_causal_visibility(bars_1h, decision_ms)

    if len(bars_1d) < WARMUP_V3 or len(bars_4h) < WARMUP_V3 or len(bars_1h) < 2:
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )

    if not _is_contiguous_tail(bars_1h[-2:], decision_ms, WIDTH_1H):
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_CONTIGUOUS_1H_TAIL",),
            router_v3_state=RegimeStateV3.UNKNOWN.value,
        )

    v3_snap = evaluate_router_v3_state(market.symbol, decision_ms, bars_1d, bars_4h)
    if v3_snap.state not in S02_V2_ADMITTED_STATES:
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=(f"ROUTER_V3_NOT_AB_{v3_snap.state.value}",),
            router_v3_state=v3_snap.state.value,
            close_price=bars_1h[-1].close,
        )
    if v3_snap.direction not in (Direction.UP, Direction.DOWN):
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("ROUTER_V3_DIRECTION_UNKNOWN",),
            router_v3_state=v3_snap.state.value,
            close_price=bars_1h[-1].close,
        )

    eval_input = StrategyEvaluationInput(
        generation_id=_ZERO_SHA256,
        cycle_ms=decision_ms,
        bar_cutoff_ms=decision_ms,
        symbol=market.symbol,
        evidence_lane="STAGE2A_OFFLINE_RESEARCH",
        source_origin="DEV_RESEARCH_SQLITE",
        source_publication_sha256=_ZERO_SHA256,
        bars={
            "1d": tuple(bars_1d[-WARMUP_V3:]),
            "4h": tuple(bars_4h[-WARMUP_V3:]),
            "1h": tuple(bars_1h[-4:]),
        },
        funding=(),
        oi=(),
        context={},
    )
    cand = swing_candidate(eval_input, SWING_SHORT_SPEC, v3_snap.direction)
    if cand is None:
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_1H_PULLBACK_RECLAIM_TRIGGER",),
            router_v3_state=v3_snap.state.value,
            close_price=bars_1h[-1].close,
        )

    sign = 1 if cand.direction == "LONG" else -1
    d_stop_price = sign * (cand.reference_price - cand.invalidation_price)
    if d_stop_price <= ZERO or cand.reference_price <= ZERO:
        return CandidateSignalEvaluation(
            strategy_id=S02_V2_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=cand.direction,
            reasons=("INVALID_STRUCTURAL_STOP",),
            router_v3_state=v3_snap.state.value,
            close_price=cand.reference_price,
        )

    d_stop_bps = (d_stop_price / cand.reference_price) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= d_stop_bps <= cfg.stop_corridor_max_bps
    reasons: list[str] = []
    if cfg.enforce_stop_corridor and not passed_corridor:
        if d_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    return CandidateSignalEvaluation(
        strategy_id=S02_V2_STRATEGY_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=cand.direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=cand.reference_price,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=True,
        passed_stop_corridor=passed_corridor,
    )


# ---------------------------------------------------------------------------
# Candidate A: VOL_COMP_FLOW_RELEASE_V1 (Vol Compression Coil + Flow Breakout)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VolCompFlowReleaseConfig:
    """Locked configuration for ``VOL_COMP_FLOW_RELEASE_V1``."""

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

    def __post_init__(self) -> None:
        if self.bb_period_4h < 5 or self.atr_period_4h < 5:
            raise ResearchError("bb_period_4h and atr_period_4h must be >= 5")
        if self.comp_lookback_4h < 40:
            raise ResearchError("comp_lookback_4h must be >= 40")
        if not (ZERO < self.comp_quantile < D(1)):
            raise ResearchError("comp_quantile must lie in (0, 1)")
        if self.donchian_lookback_4h < 5:
            raise ResearchError("donchian_lookback_4h must be >= 5")
        if self.tr_expansion_mult <= ZERO or self.tbi_4h_threshold <= ZERO:
            raise ResearchError("tr_expansion_mult and tbi_4h_threshold must be positive")
        if not (ZERO < self.stop_corridor_min_bps < self.stop_corridor_max_bps):
            raise ResearchError("Invalid stop corridor bps bounds")
        if self.max_hold_hours <= 0:
            raise ResearchError("max_hold_hours must be positive")

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def required_4h_bars(self) -> int:
        return max(
            WARMUP_V3,
            self.comp_lookback_4h + self.bb_period_4h + 1,
            self.comp_lookback_4h + self.atr_period_4h + 2,
            self.donchian_lookback_4h + 2,
        )


def build_vol_comp_flow_release_spec(
    config: VolCompFlowReleaseConfig | None = None,
) -> StrategySpec:
    """Build canonical immutable StrategySpec for ``VOL_COMP_FLOW_RELEASE_V1``."""
    cfg = config or VolCompFlowReleaseConfig()
    return StrategySpec(
        strategy_id=VOL_COMP_STRATEGY_ID,
        version="1",
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=(
            "ADAPTIVE_VOL_COMPRESSION_COIL_4H_V1",
            "DONCHIAN_20_CHANNEL_RELEASE_4H_V1",
            "TBI_4H_IMPULSE_FLOW_V1",
        ),
        entry="VOL_COMP_FLOW_RELEASE_4H_V1",
        exit="SIMPLE_CHANDELIER_7D_V1",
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
        },
        warmup_bars={"1d": WARMUP_V3, "4h": cfg.required_4h_bars},
    )


@exact
def evaluate_vol_comp_flow_release_signal(
    market: MarketSlice,
    *,
    config: VolCompFlowReleaseConfig | None = None,
) -> CandidateSignalEvaluation:
    """Causally evaluate ``VOL_COMP_FLOW_RELEASE_V1`` on a finalized 4h close."""
    cfg = config or VolCompFlowReleaseConfig()
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_4H != 0:
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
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
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )

    h4 = bars_4h[-req_4h:]
    if not _is_contiguous_tail(h4[-WARMUP_V3:], decision_ms, WIDTH_4H):
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_CONTIGUOUS_4H_TAIL",),
            router_v3_state=RegimeStateV3.UNKNOWN.value,
        )

    curr = h4[-1]
    prev = h4[-2]
    # Rule 1: Causal Donchian channel breakout on bar t relative to strictly prior bars
    prior_box = h4[-(cfg.donchian_lookback_4h + 1) : -1]
    box_high = max(b.high for b in prior_box)
    box_low = min(b.low for b in prior_box)
    if curr.close > box_high:
        direction = "LONG"
    elif curr.close < box_low:
        direction = "SHORT"
    else:
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_CHANNEL_BREAKOUT",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    # Rule 2: Prior bar t-1 volatility compression coil (bottom 35th pct of trailing 20d BBW or ATR%)
    prior_h4 = h4[:-1]
    prior_closes = tuple(b.close for b in prior_h4)
    bbw_seq = compute_bb_width_series(prior_closes, cfg.bb_period_4h)
    atr_seq_full = atr_series(h4, cfg.atr_period_4h)
    atr_curr = atr_seq_full[-1]
    atr_prev = atr_seq_full[-2]
    if atr_curr <= ZERO or atr_prev <= ZERO:
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    bbw_window = bbw_seq[-cfg.comp_lookback_4h :]
    bbw_prev = bbw_window[-1]
    bbw_thresh = percentile(sorted(bbw_window), cfg.comp_quantile)

    # Relative ATR% over prior comp_lookback_4h bars
    atr_prior_tail = atr_seq_full[-(cfg.comp_lookback_4h + 1) : -1]
    close_prior_tail = prior_closes[-cfg.comp_lookback_4h :]
    atr_pct_window = [
        a / c for a, c in zip(atr_prior_tail, close_prior_tail, strict=True) if c > ZERO
    ]
    atr_pct_prev = atr_pct_window[-1]
    atr_pct_thresh = percentile(sorted(atr_pct_window), cfg.comp_quantile)

    reasons: list[str] = []
    compressed_coil = (bbw_prev <= bbw_thresh) or (atr_pct_prev <= atr_pct_thresh)
    if not compressed_coil:
        reasons.append("NO_PRIOR_VOL_COMPRESSION_COIL")

    # Rule 3: Range expansion on breakout bar t
    tr_curr = compute_true_range(prev, curr)
    if tr_curr < cfg.tr_expansion_mult * atr_prev:
        reasons.append("RANGE_EXPANSION_NOT_MET")

    # Rule 4: Instantaneous 4H taker order-flow impulse confirmation
    try:
        tbi_4h = compute_tbi_4h(curr)
    except ResearchError:
        return CandidateSignalEvaluation(
            strategy_id=VOL_COMP_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("MISSING_OR_INVALID_TBI_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )
    if direction == "LONG" and tbi_4h < cfg.tbi_4h_threshold:
        reasons.append("TBI_4H_BELOW_LONG_THRESHOLD")
    elif direction == "SHORT" and tbi_4h > -cfg.tbi_4h_threshold:
        reasons.append("TBI_4H_ABOVE_SHORT_THRESHOLD")

    # Rule 5: Router V3 exclude State F (SHOCK_DISLOCATION) only
    v3_snap = evaluate_router_v3_state(market.symbol, decision_ms, bars_1d, h4[-WARMUP_V3:])
    if v3_snap.state == RegimeStateV3.SHOCK_DISLOCATION:
        reasons.append("ROUTER_V3_STATE_F_SHOCK_DISLOCATION")
    elif v3_snap.state in {RegimeStateV3.INSUFFICIENT_WARMUP, RegimeStateV3.UNKNOWN}:
        reasons.append(f"ROUTER_V3_{v3_snap.state.value}")

    passed_core = len(reasons) == 0

    # Stop corridor gate: d_stop = 2.5 * ATR_14(4h) in [260, 800] bps
    d_stop_price = cfg.stop_atr_mult * atr_curr
    d_stop_bps = (d_stop_price / curr.close) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= d_stop_bps <= cfg.stop_corridor_max_bps
    if not passed_corridor:
        if d_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    return CandidateSignalEvaluation(
        strategy_id=VOL_COMP_STRATEGY_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=curr.close,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=passed_core,
        passed_stop_corridor=passed_corridor,
    )


# ---------------------------------------------------------------------------
# Candidate B: CROWDING_EXHAUSTION_SWING_REV_V1 (Funding-Skew + Flow Flip Rev)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CrowdingExhaustionRevConfig:
    """Locked configuration for ``CROWDING_EXHAUSTION_SWING_REV_V1``."""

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

    def __post_init__(self) -> None:
        if self.ema_period_4h < 5 or self.atr_period_4h < 5:
            raise ResearchError("ema_period_4h and atr_period_4h must be >= 5")
        if self.stretch_atr_mult <= ZERO or self.funding_skew_min_bps <= ZERO:
            raise ResearchError("stretch_atr_mult and funding_skew_min_bps must be positive")
        if self.funding_short_settles < 1 or self.funding_baseline_settles < self.funding_short_settles:
            raise ResearchError("Invalid funding lookback settle counts")
        if self.tbi_4h_flip_threshold <= ZERO:
            raise ResearchError("tbi_4h_flip_threshold must be positive")
        if not (ZERO < self.stop_corridor_min_bps < self.stop_corridor_max_bps):
            raise ResearchError("Invalid stop corridor bps bounds")
        if self.max_hold_hours <= 0:
            raise ResearchError("max_hold_hours must be positive")

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def required_4h_bars(self) -> int:
        return max(WARMUP_V3, self.ema_period_4h + 10, self.atr_period_4h + 10)


def build_crowding_exhaustion_rev_spec(
    config: CrowdingExhaustionRevConfig | None = None,
) -> StrategySpec:
    """Build canonical immutable StrategySpec for ``CROWDING_EXHAUSTION_SWING_REV_V1``."""
    cfg = config or CrowdingExhaustionRevConfig()
    return StrategySpec(
        strategy_id=CROWDING_REV_STRATEGY_ID,
        version="1",
        regime="ROUTER_V3_EXCLUDE_STATE_F_ONLY",
        factors=(
            "PRICE_STRETCH_EMA30_4H_V1",
            "RELATIVE_FUNDING_CROWDING_SKEW_V1",
            "TBI_4H_EXHAUSTION_FLIP_V1",
        ),
        entry="CROWDING_EXHAUSTION_SWING_REV_4H_V1",
        exit="MEAN_REV_EMA30_OR_1_75R_MAKER_5D_V1",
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
        },
        warmup_bars={
            "1d": WARMUP_V3,
            "4h": cfg.required_4h_bars,
            "funding": cfg.funding_baseline_settles,
        },
    )


@exact
def evaluate_crowding_exhaustion_rev_signal(
    market: MarketSlice,
    *,
    config: CrowdingExhaustionRevConfig | None = None,
) -> CandidateSignalEvaluation:
    """Causally evaluate ``CROWDING_EXHAUSTION_SWING_REV_V1`` on a finalized 4h close."""
    cfg = config or CrowdingExhaustionRevConfig()
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_4H != 0:
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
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
    if (
        len(bars_4h) < req_4h
        or len(bars_1d) < WARMUP_V3
        or len(funding) < cfg.funding_baseline_settles
    ):
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )

    h4 = bars_4h[-req_4h:]
    if not _is_contiguous_tail(h4[-WARMUP_V3:], decision_ms, WIDTH_4H):
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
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
    atr_prev = atr_seq[-2]
    atr_curr = atr_seq[-1]
    if atr_prev <= ZERO or atr_curr <= ZERO:
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    # Rule 1: Prior bar t-1 multi-day overextension vs EMA_30(4h) -> contrarian direction
    stretch_r = (prev.close - ema_prev) / atr_prev
    if stretch_r >= cfg.stretch_atr_mult:
        direction = "SHORT"  # Fade upward overextension
    elif stretch_r <= -cfg.stretch_atr_mult:
        direction = "LONG"  # Fade downward washout
    else:
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_PRICE_OVEREXTENSION",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )

    # Rule 2: Relative funding crowding skew (trailing 24h mean vs trailing 30d rolling median)
    fund_tail = funding[-cfg.funding_baseline_settles :]
    rates_bps = [f.rate * BPS for f in fund_tail]
    r_24h_bps = sum(rates_bps[-cfg.funding_short_settles :], ZERO) / D(cfg.funding_short_settles)
    med_30d_bps = exact_median(rates_bps)
    funding_skew_bps = r_24h_bps - med_30d_bps

    reasons: list[str] = []
    if direction == "SHORT" and funding_skew_bps < cfg.funding_skew_min_bps:
        reasons.append("FUNDING_NOT_CROWDED_LONG")
    elif direction == "LONG" and funding_skew_bps > -cfg.funding_skew_min_bps:
        reasons.append("FUNDING_NOT_CROWDED_SHORT")

    # Rule 3: Bar-t taker order-flow exhaustion flip + directional rejection close
    try:
        tbi_4h = compute_tbi_4h(curr)
    except ResearchError:
        return CandidateSignalEvaluation(
            strategy_id=CROWDING_REV_STRATEGY_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("MISSING_OR_INVALID_TBI_4H",),
            router_v3_state="NOT_EVALUATED",
            close_price=curr.close,
        )
    if direction == "SHORT":
        if tbi_4h > -cfg.tbi_4h_flip_threshold or curr.close >= prev.close:
            reasons.append("NO_BEARISH_FLOW_REVERSAL_FLIP")
    else:
        if tbi_4h < cfg.tbi_4h_flip_threshold or curr.close <= prev.close:
            reasons.append("NO_BULLISH_FLOW_REVERSAL_FLIP")

    # Rule 4: Router V3 exclude State F (SHOCK_DISLOCATION) only
    v3_snap = evaluate_router_v3_state(market.symbol, decision_ms, bars_1d, h4[-WARMUP_V3:])
    if v3_snap.state == RegimeStateV3.SHOCK_DISLOCATION:
        reasons.append("ROUTER_V3_STATE_F_SHOCK_DISLOCATION")
    elif v3_snap.state in {RegimeStateV3.INSUFFICIENT_WARMUP, RegimeStateV3.UNKNOWN}:
        reasons.append(f"ROUTER_V3_{v3_snap.state.value}")

    passed_core = len(reasons) == 0

    # Stop corridor gate: d_stop = 2.5 * ATR_14(4h) in [260, 800] bps
    d_stop_price = cfg.stop_atr_mult * atr_curr
    d_stop_bps = (d_stop_price / curr.close) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= d_stop_bps <= cfg.stop_corridor_max_bps
    if not passed_corridor:
        if d_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    return CandidateSignalEvaluation(
        strategy_id=CROWDING_REV_STRATEGY_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=curr.close,
        d_stop_price=d_stop_price,
        d_stop_bps=d_stop_bps,
        passed_core_rules_before_corridor=passed_core,
        passed_stop_corridor=passed_corridor,
    )


# ---------------------------------------------------------------------------
# Outcome-Blind Pre-Cut Orthogonality & Debouncing Utilities (0 Returns)
# ---------------------------------------------------------------------------


def _debounce_event_dicts(
    events: Sequence[dict[str, Any]],
    gap_ms: int,
    *,
    plan: SwingMacroContiguousPlan,
    part_name: str,
) -> dict[str, Any]:
    kept: list[dict[str, Any]] = []
    by_sym: dict[str, int] = {}
    by_q: dict[str, int] = {q: 0 for q, _ in plan.quarters} if part_name == "OOS" else {}
    by_dir: dict[str, int] = {"LONG": 0, "SHORT": 0}
    blocks: set[int] = set()
    for sym in FLOW_TREND_UNIVERSE:
        sym_ev = sorted((e for e in events if e["symbol"] == sym), key=lambda x: x["decision_ms"])
        last_ms: int | None = None
        cnt = 0
        for e in sym_ev:
            if last_ms is None or e["decision_ms"] - last_ms >= gap_ms:
                kept.append(e)
                last_ms = e["decision_ms"]
                cnt += 1
                blocks.add(e["block_14d"])
                by_dir[e["direction"]] += 1
                if part_name == "OOS" and e["quarter"] is not None:
                    by_q[e["quarter"]] += 1
        by_sym[sym] = cnt
    return {
        "total": len(kept),
        "by_symbol": by_sym,
        "active_symbols": sum(1 for c in by_sym.values() if c > 0),
        "by_direction": by_dir,
        "by_quarter": by_q,
        "active_quarters": sum(1 for c in by_q.values() if c > 0) if part_name == "OOS" else None,
        "q6_count": by_q.get("Q6", 0) if part_name == "OOS" else None,
        "active_14d_blocks": len(blocks),
        "events_kept": kept,
    }


@exact
def compute_precut_signal_orthogonality(
    candidate_events: Sequence[tuple[str, int, str]],
    anchor_events: Sequence[tuple[str, int, str]],
    *,
    window_ms: int = 24 * HOUR,
) -> dict[str, Any]:
    """Compute strictly outcome-blind firing-time overlap vs ``FLOW_VOL_TREND_V1`` anchor.

    Uses ONLY pre-cut ``(symbol, decision_ms, direction)`` triples; zero prices or returns.
    """
    n_cand = len(candidate_events)
    if n_cand == 0:
        return {
            "candidate_events": 0,
            "anchor_events": len(anchor_events),
            "exact_same_bar_same_dir": 0,
            "exact_same_bar_same_dir_rate": "0.0000",
            "within_24h_same_dir": 0,
            "within_24h_same_dir_rate": "0.0000",
            "within_24h_opp_dir": 0,
            "within_24h_opp_dir_rate": "0.0000",
        }

    anchor_by_sym: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for sym, ts, direction in anchor_events:
        anchor_by_sym[sym].append((ts, direction))

    exact_same = 0
    near_same = 0
    near_opp = 0
    for sym, ts, direction in candidate_events:
        sym_anchors = anchor_by_sym.get(sym, ())
        if any(a_ts == ts and a_dir == direction for a_ts, a_dir in sym_anchors):
            exact_same += 1
        if any(abs(a_ts - ts) <= window_ms and a_dir == direction for a_ts, a_dir in sym_anchors):
            near_same += 1
        if any(abs(a_ts - ts) <= window_ms and a_dir != direction for a_ts, a_dir in sym_anchors):
            near_opp += 1

    return {
        "candidate_events": n_cand,
        "anchor_events": len(anchor_events),
        "exact_same_bar_same_dir": exact_same,
        "exact_same_bar_same_dir_rate": str((D(exact_same) / D(n_cand)).quantize(D("0.0001"))),
        "within_24h_same_dir": near_same,
        "within_24h_same_dir_rate": str((D(near_same) / D(n_cand)).quantize(D("0.0001"))),
        "within_24h_opp_dir": near_opp,
        "within_24h_opp_dir_rate": str((D(near_opp) / D(n_cand)).quantize(D("0.0001"))),
    }


def _summarize_stops(values: Sequence[Decimal]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "min_bps": str(ordered[0].quantize(D("0.01"))),
        "p10_bps": str(percentile(ordered, D("0.10")).quantize(D("0.01"))),
        "median_bps": str(percentile(ordered, D("0.50")).quantize(D("0.01"))),
        "p90_bps": str(percentile(ordered, D("0.90")).quantize(D("0.01"))),
        "max_bps": str(ordered[-1].quantize(D("0.01"))),
    }


# ---------------------------------------------------------------------------
# Causal Invariance Verification Probes (0 Forward Returns)
# ---------------------------------------------------------------------------


def _perturb_kline(bar: Kline) -> Kline:
    return Kline(
        symbol=bar.symbol,
        frame=bar.frame,
        open_ms=bar.open_ms,
        close_ms=bar.close_ms,
        available_ms=bar.available_ms,
        open=bar.open * D("1.50"),
        high=bar.high * D("2.00"),
        low=bar.low * D("0.50"),
        close=bar.close * D("1.75"),
        volume=bar.volume * D("10"),
        quote_volume=(bar.quote_volume or D("1")) * D("10"),
        trade_count=bar.trade_count,
        taker_buy_volume=(bar.taker_buy_volume or ZERO),
        taker_buy_quote_volume=(bar.taker_buy_quote_volume or ZERO),
    )


@exact
def _verify_candidate_causal_invariance(
    *,
    symbol: str,
    bars_1d: Sequence[Kline],
    bars_4h: Sequence[Kline],
    bars_1h: Sequence[Kline] | None,
    funding: Sequence[Funding] | None,
    evaluator: Any,
    primary_frame: str,
    min_primary_idx: int,
    h4_window: int,
) -> dict[str, Any]:
    """Verify truncated-tape invariance & unclosed-bar LookaheadError rejection."""
    primary_bars = bars_1h if primary_frame == "1h" else bars_4h
    assert primary_bars is not None
    d1_closes = [b.close_ms for b in bars_1d]
    h4_closes = [b.close_ms for b in bars_4h]
    fund_times = [f.available_ms for f in funding] if funding is not None else []

    step = max(1, (len(primary_bars) - min_primary_idx - 2) // 10)
    probes = list(range(min_primary_idx + 5, len(primary_bars) - 2, step))[:9]
    probes_checked = 0
    mismatches = 0

    for idx in probes:
        decision_ms = primary_bars[idx].close_ms
        d1_end = bisect_right(d1_closes, decision_ms)
        if d1_end < WARMUP_V3:
            continue
        if primary_frame == "1h":
            h4_end = bisect_right(h4_closes, decision_ms)
            if h4_end < WARMUP_V3 or idx < 4:
                continue
            base_bars = {
                "1d": tuple(bars_1d[max(0, d1_end - WARMUP_V3) : d1_end]),
                "4h": tuple(bars_4h[max(0, h4_end - WARMUP_V3) : h4_end]),
                "1h": tuple(primary_bars[idx - 3 : idx + 1]),
            }
            pert_primary = (*primary_bars[: idx + 1], _perturb_kline(primary_bars[idx + 1]))
            re_bars = {
                "1d": base_bars["1d"],
                "4h": base_bars["4h"],
                "1h": tuple(b for b in pert_primary if b.available_ms <= decision_ms)[-4:],
            }
            base_fund: tuple[Funding, ...] = ()
            re_fund: tuple[Funding, ...] = ()
        else:
            if idx + 1 < h4_window:
                continue
            base_bars = {
                "1d": tuple(bars_1d[max(0, d1_end - WARMUP_V3) : d1_end]),
                "4h": tuple(bars_4h[idx + 1 - h4_window : idx + 1]),
            }
            pert_h4 = (*bars_4h[: idx + 1], _perturb_kline(bars_4h[idx + 1]))
            re_bars = {
                "1d": base_bars["1d"],
                "4h": tuple(b for b in pert_h4 if b.available_ms <= decision_ms)[-h4_window:],
            }
            if funding is not None:
                f_end = bisect_right(fund_times, decision_ms)
                base_fund = tuple(funding[max(0, f_end - CR_FUNDING_BASELINE_SETTLES) : f_end])
                if f_end < len(funding):
                    fut_f = funding[f_end]
                    pert_f = Funding(
                        symbol=fut_f.symbol,
                        funding_time_ms=fut_f.funding_time_ms,
                        available_ms=fut_f.available_ms,
                        rate=fut_f.rate + D("0.01"),
                        mark_price=None,
                        interval_hours=fut_f.interval_hours,
                    )
                    re_fund = tuple(
                        f
                        for f in (*funding[:f_end], pert_f)
                        if f.available_ms <= decision_ms
                    )[-CR_FUNDING_BASELINE_SETTLES:]
                else:
                    re_fund = base_fund
            else:
                base_fund = ()
                re_fund = ()

        ev_orig = evaluator(MarketSlice(symbol, decision_ms, base_bars, funding=base_fund))
        ev_re = evaluator(MarketSlice(symbol, decision_ms, re_bars, funding=re_fund))
        if ev_orig != ev_re:
            mismatches += 1
        probes_checked += 1

    lookahead_blocked = False
    if len(primary_bars) > min_primary_idx + 2:
        t_idx = min_primary_idx + 1
        d_ms = primary_bars[t_idx].close_ms
        try:
            MarketSlice(symbol, d_ms, {primary_frame: (primary_bars[t_idx], primary_bars[t_idx + 1])})
        except LookaheadError:
            lookahead_blocked = True

    return {
        "probes_checked": probes_checked,
        "invariance_mismatches": mismatches,
        "lookahead_blocked": lookahead_blocked,
        "passed": probes_checked > 0 and mismatches == 0 and lookahead_blocked,
    }


# ---------------------------------------------------------------------------
# Unified 0-Trial Multi-Mechanism L1 Scanner (dev_research.sqlite Read-Only)
# ---------------------------------------------------------------------------


@exact
def run_sci05_multi_mechanism_l1_scan(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
) -> dict[str, Any]:
    """Run 0-trial, outcome-blind pre-cut L1 screening for S02-V2 + 2 new SCI-05 candidates.

    Strictly zero forward returns, zero PnL, zero OI reads, ``HOLDOUT = LOCKED``.
    """
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)
    conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    try:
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
                rows = conn.execute(
                    "SELECT * FROM klines WHERE symbol=? AND frame=? AND available_ms < ? ORDER BY open_ms",
                    (sym, frame, HOLDOUT_START_MS),
                ).fetchall()
                target[sym] = tuple(_decode("klines", r) for r in rows)
            f_rows = conn.execute(
                "SELECT symbol, funding_time_ms, available_ms, rate, interval_hours, availability_basis "
                "FROM funding WHERE symbol=? AND funding_time_ms < ? ORDER BY funding_time_ms",
                (sym, HOLDOUT_START_MS),
            ).fetchall()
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
    finally:
        conn.close()

    # Collect FLOW_VOL_TREND_V1 pre-cut OOS anchor signals (timestamps + directions ONLY, 0 returns)
    flow_cfg = FlowVolTrendConfig()
    flow_plan = swing_macro_contiguous_plan(max_hold_ms=flow_cfg.max_hold_ms)
    flow_oos_win = flow_plan.entry_window("OOS")
    flow_anchor_raw: list[tuple[str, int, str]] = []
    for sym in FLOW_TREND_UNIVERSE:
        b4 = bars_4h_by_sym[sym]
        b1 = bars_1d_by_sym[sym]
        d1_closes = [b.close_ms for b in b1]
        for idx, bar in enumerate(b4):
            d_ms = bar.close_ms
            if not flow_oos_win.contains(d_ms):
                continue
            d1_end = bisect_right(d1_closes, d_ms)
            ms = MarketSlice(
                sym,
                d_ms,
                {
                    "4h": b4[max(0, idx + 1 - flow_cfg.indicator_window_4h) : idx + 1],
                    "1d": b1[max(0, d1_end - max(WARMUP_V3, flow_cfg.barrier_window_1d)) : d1_end],
                },
            )
            ev = evaluate_flow_vol_trend_signal(ms, config=flow_cfg, compute_barrier=False)
            if ev.eligible and ev.direction is not None:
                flow_anchor_raw.append((sym, d_ms, ev.direction))

    def scan_4h_candidate(
        *,
        strategy_id: str,
        spec: StrategySpec,
        max_hold_ms: int,
        h4_window: int,
        uses_funding: bool,
        evaluator: Any,
        debounce_primary_hours: int = 48,
    ) -> dict[str, Any]:
        plan = swing_macro_contiguous_plan(max_hold_ms=max_hold_ms)

        def scan_part(part_name: str) -> dict[str, Any]:
            entry_win = plan.entry_window(part_name)
            outer_win = plan.outer_window(part_name)
            total_bars = 0
            valid_bars = 0
            boundary_violations = 0
            core_before_corridor = 0
            corridor_pass = 0
            too_tight = 0
            too_wide = 0
            d_stop_vals: list[Decimal] = []
            raw_events: list[dict[str, Any]] = []
            state_counts: dict[str, int] = defaultdict(int)

            for sym in FLOW_TREND_UNIVERSE:
                b4 = bars_4h_by_sym[sym]
                b1 = bars_1d_by_sym[sym]
                d1_closes = [b.close_ms for b in b1]
                f_rows = funding_by_sym[sym]
                f_times = [f.available_ms for f in f_rows]

                for idx, bar in enumerate(b4):
                    d_ms = bar.close_ms
                    if not entry_win.contains(d_ms):
                        continue
                    total_bars += 1
                    flow_ok = (
                        bar.quote_volume is not None
                        and bar.taker_buy_quote_volume is not None
                        and bar.quote_volume > ZERO
                        and ZERO <= bar.taker_buy_quote_volume <= bar.quote_volume
                    )
                    f_end = bisect_right(f_times, d_ms) if uses_funding else 0
                    fund_ok = (not uses_funding) or (f_end >= CR_FUNDING_BASELINE_SETTLES)
                    if flow_ok and fund_ok:
                        valid_bars += 1
                    if not verify_swing_macro_entry_boundary(
                        d_ms, partition=part_name, max_hold_ms=max_hold_ms, plan=plan
                    ):
                        boundary_violations += 1

                    d1_end = bisect_right(d1_closes, d_ms)
                    ms = MarketSlice(
                        sym,
                        d_ms,
                        {
                            "4h": b4[max(0, idx + 1 - h4_window) : idx + 1],
                            "1d": b1[max(0, d1_end - WARMUP_V3) : d1_end],
                        },
                        funding=(
                            f_rows[max(0, f_end - CR_FUNDING_BASELINE_SETTLES) : f_end]
                            if uses_funding
                            else ()
                        ),
                    )
                    ev = evaluator(ms)
                    if ev.router_v3_state != "NOT_EVALUATED":
                        state_counts[ev.router_v3_state] += 1
                    if ev.passed_core_rules_before_corridor:
                        core_before_corridor += 1
                        if ev.d_stop_bps is not None:
                            d_stop_vals.append(ev.d_stop_bps)
                        if ev.passed_stop_corridor:
                            corridor_pass += 1
                        elif "VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT" in ev.reasons:
                            too_tight += 1
                        elif "VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE" in ev.reasons:
                            too_wide += 1
                    if ev.eligible and ev.direction is not None:
                        q_lbl = plan.assign_quarter(d_ms) if part_name == "OOS" else "DEV"
                        b_idx = plan.assign_block_index(d_ms, partition=part_name)
                        raw_events.append(
                            {
                                "symbol": sym,
                                "decision_ms": d_ms,
                                "direction": ev.direction,
                                "quarter": q_lbl,
                                "block_14d": b_idx,
                                "d_stop_bps": str(ev.d_stop_bps.quantize(D("0.01")))
                                if ev.d_stop_bps is not None
                                else None,
                            }
                        )

            db_primary = _debounce_event_dicts(
                raw_events, debounce_primary_hours * HOUR, plan=plan, part_name=part_name
            )
            db_max_hold = _debounce_event_dicts(
                raw_events, max_hold_ms, plan=plan, part_name=part_name
            )
            completeness = D(valid_bars) / D(total_bars) if total_bars > 0 else ZERO
            corridor_rate = (
                D(corridor_pass) / D(core_before_corridor) if core_before_corridor > 0 else ZERO
            )
            orth = (
                compute_precut_signal_orthogonality(
                    [(e["symbol"], e["decision_ms"], e["direction"]) for e in db_primary["events_kept"]],
                    flow_anchor_raw,
                )
                if part_name == "OOS"
                else None
            )
            db_primary_clean = {k: v for k, v in db_primary.items() if k != "events_kept"}
            db_max_clean = {k: v for k, v in db_max_hold.items() if k != "events_kept"}
            return {
                "partition": part_name,
                "entry_window_ms": [entry_win.start_ms, entry_win.end_ms],
                "outer_window_ms": [outer_win.start_ms, outer_win.end_ms],
                "total_bars": total_bars,
                "valid_bars": valid_bars,
                "data_completeness": str(completeness.quantize(D("0.000001"))),
                "boundary_violations": boundary_violations,
                "core_pass_before_corridor": core_before_corridor,
                "corridor_pass": corridor_pass,
                "corridor_pass_rate": str(corridor_rate.quantize(D("0.0001"))),
                "corridor_veto_too_tight_lt_260bps": too_tight,
                "corridor_veto_too_wide_gt_800bps": too_wide,
                "d_stop_bps_distribution": _summarize_stops(d_stop_vals),
                "router_v3_states_evaluated": dict(sorted(state_counts.items())),
                "raw_eligible_total": len(raw_events),
                "debounced": {
                    f"{debounce_primary_hours}h": db_primary_clean,
                    f"{max_hold_ms // HOUR}h_max_hold_lb": db_max_clean,
                },
                "orthogonality_vs_flow_vol_trend": orth,
            }

        oos = scan_part("OOS")
        dev = scan_part("DEV")
        inv_by_sym = {
            sym: _verify_candidate_causal_invariance(
                symbol=sym,
                bars_1d=bars_1d_by_sym[sym],
                bars_4h=bars_4h_by_sym[sym],
                bars_1h=None,
                funding=funding_by_sym[sym] if uses_funding else None,
                evaluator=evaluator,
                primary_frame="4h",
                min_primary_idx=h4_window + 5,
                h4_window=h4_window,
            )
            for sym in FLOW_TREND_UNIVERSE
        }
        inv_pass = all(v["passed"] for v in inv_by_sym.values())
        oos_db = oos["debounced"][f"{debounce_primary_hours}h"]
        checks = {
            "data_completeness_ge_99_5pct": D(oos["data_completeness"]) >= L1_MIN_FLOW_COMPLETENESS,
            "causal_invariance_pass": inv_pass,
            "opportunities_ge_30_debounced": oos_db["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
            "active_quarters_ge_4_of_6": (oos_db["active_quarters"] or 0) >= L1_MIN_ACTIVE_QUARTERS,
            "active_symbols_3_of_3": oos_db["active_symbols"] >= L1_MIN_ACTIVE_SYMBOLS,
            "active_14d_blocks_ge_12": oos_db["active_14d_blocks"] >= L1_MIN_ACTIVE_14D_BLOCKS,
            "zero_boundary_violations": oos["boundary_violations"] == 0,
        }
        verdict = "L1_PASS" if all(checks.values()) else "HARD_KILL_AT_0_TRIALS"
        return {
            "strategy_id": strategy_id,
            "spec_hash": spec.spec_hash,
            "spec_parameters": dict(spec.parameters),
            "max_hold_hours": max_hold_ms // HOUR,
            "causal_invariance": {"passed": inv_pass, "by_symbol": inv_by_sym},
            "oos_contiguous": oos,
            "dev_diagnostic": dev,
            "gate_checks": checks,
            "l1_verdict": verdict,
        }

    # --- 1. S02-V2 (1h trigger / 4h setup / V3 States A & B, 48h cap) ---
    s02_cfg = S02V2AuditConfig(enforce_stop_corridor=False)
    s02_spec = build_s02_v2_spec(s02_cfg)
    s02_plan = swing_macro_contiguous_plan(max_hold_ms=s02_cfg.max_hold_ms)

    def scan_s02_part(part_name: str) -> dict[str, Any]:
        entry_win = s02_plan.entry_window(part_name)
        outer_win = s02_plan.outer_window(part_name)
        total_1h = 0
        valid_1h = 0
        boundary_violations = 0
        core_raw = 0
        corridor_pass = 0
        too_tight = 0
        too_wide = 0
        d_stop_vals: list[Decimal] = []
        raw_events: list[dict[str, Any]] = []
        corridor_events: list[dict[str, Any]] = []
        v3_state_counts: dict[str, int] = defaultdict(int)

        for sym in FLOW_TREND_UNIVERSE:
            b1 = bars_1d_by_sym[sym]
            b4 = bars_4h_by_sym[sym]
            b1h = bars_1h_by_sym[sym]
            d1_closes = [b.close_ms for b in b1]
            h4_closes = [b.close_ms for b in b4]

            # Cache Router V3 state strictly per finalized (d1_end, h4_end) pair (exact causal parity!)
            v3_cache: dict[tuple[int, int], Any] = {}
            for idx, bar in enumerate(b1h):
                d_ms = bar.close_ms
                if not entry_win.contains(d_ms):
                    continue
                total_1h += 1
                if bar.close > ZERO and bar.volume >= ZERO:
                    valid_1h += 1
                if not verify_swing_macro_entry_boundary(
                    d_ms, partition=part_name, max_hold_ms=s02_cfg.max_hold_ms, plan=s02_plan
                ):
                    boundary_violations += 1

                d1_end = bisect_right(d1_closes, d_ms)
                h4_end = bisect_right(h4_closes, d_ms)
                if d1_end < WARMUP_V3 or h4_end < WARMUP_V3 or idx < 3:
                    continue
                cache_key = (d1_end, h4_end)
                v3_snap = v3_cache.get(cache_key)
                if v3_snap is None:
                    v3_snap = evaluate_router_v3_state(
                        sym,
                        d_ms,
                        b1[max(0, d1_end - WARMUP_V3) : d1_end],
                        b4[max(0, h4_end - WARMUP_V3) : h4_end],
                    )
                    v3_cache[cache_key] = v3_snap
                v3_state_counts[v3_snap.state.value] += 1
                if v3_snap.state not in S02_V2_ADMITTED_STATES:
                    continue

                ms = MarketSlice(
                    sym,
                    d_ms,
                    {
                        "1d": b1[max(0, d1_end - WARMUP_V3) : d1_end],
                        "4h": b4[max(0, h4_end - WARMUP_V3) : h4_end],
                        "1h": b1h[idx - 3 : idx + 1],
                    },
                )
                ev = evaluate_s02_v2_signal(ms, config=s02_cfg)
                if ev.eligible and ev.direction is not None and ev.d_stop_bps is not None:
                    core_raw += 1
                    d_stop_vals.append(ev.d_stop_bps)
                    q_lbl = s02_plan.assign_quarter(d_ms) if part_name == "OOS" else "DEV"
                    b_idx = s02_plan.assign_block_index(d_ms, partition=part_name)
                    rec = {
                        "symbol": sym,
                        "decision_ms": d_ms,
                        "direction": ev.direction,
                        "quarter": q_lbl,
                        "block_14d": b_idx,
                        "d_stop_bps": str(ev.d_stop_bps.quantize(D("0.01"))),
                    }
                    raw_events.append(rec)
                    if ev.passed_stop_corridor:
                        corridor_pass += 1
                        corridor_events.append(rec)
                    elif ev.d_stop_bps < s02_cfg.stop_corridor_min_bps:
                        too_tight += 1
                    else:
                        too_wide += 1

        db_raw_48h = _debounce_event_dicts(raw_events, 48 * HOUR, plan=s02_plan, part_name=part_name)
        db_raw_24h = _debounce_event_dicts(raw_events, 24 * HOUR, plan=s02_plan, part_name=part_name)
        db_corr_48h = _debounce_event_dicts(
            corridor_events, 48 * HOUR, plan=s02_plan, part_name=part_name
        )
        completeness = D(valid_1h) / D(total_1h) if total_1h > 0 else ZERO
        corridor_rate = D(corridor_pass) / D(core_raw) if core_raw > 0 else ZERO
        orth = (
            compute_precut_signal_orthogonality(
                [(e["symbol"], e["decision_ms"], e["direction"]) for e in db_raw_48h["events_kept"]],
                flow_anchor_raw,
            )
            if part_name == "OOS"
            else None
        )
        return {
            "partition": part_name,
            "entry_window_ms": [entry_win.start_ms, entry_win.end_ms],
            "outer_window_ms": [outer_win.start_ms, outer_win.end_ms],
            "total_1h_bars": total_1h,
            "valid_1h_bars": valid_1h,
            "data_completeness": str(completeness.quantize(D("0.000001"))),
            "boundary_violations": boundary_violations,
            "v3_state_1h_distribution": dict(sorted(v3_state_counts.items())),
            "core_pass_before_corridor": core_raw,
            "corridor_pass": corridor_pass,
            "corridor_pass_rate": str(corridor_rate.quantize(D("0.0001"))),
            "corridor_veto_too_tight_lt_260bps": too_tight,
            "corridor_veto_too_wide_gt_800bps": too_wide,
            "d_stop_bps_distribution": _summarize_stops(d_stop_vals),
            "raw_eligible_total": len(raw_events),
            "debounced_raw": {
                "24h": {k: v for k, v in db_raw_24h.items() if k != "events_kept"},
                "48h_max_hold_lb": {k: v for k, v in db_raw_48h.items() if k != "events_kept"},
            },
            "debounced_corridor_260_800bps": {
                "48h_max_hold_lb": {k: v for k, v in db_corr_48h.items() if k != "events_kept"},
            },
            "orthogonality_vs_flow_vol_trend": orth,
        }

    s02_oos = scan_s02_part("OOS")
    s02_dev = scan_s02_part("DEV")
    s02_inv_by_sym = {
        sym: _verify_candidate_causal_invariance(
            symbol=sym,
            bars_1d=bars_1d_by_sym[sym],
            bars_4h=bars_4h_by_sym[sym],
            bars_1h=bars_1h_by_sym[sym],
            funding=None,
            evaluator=lambda ms: evaluate_s02_v2_signal(ms, config=s02_cfg),
            primary_frame="1h",
            min_primary_idx=WARMUP_V3 * 24 + 10,
            h4_window=WARMUP_V3,
        )
        for sym in FLOW_TREND_UNIVERSE
    }
    s02_inv_pass = all(v["passed"] for v in s02_inv_by_sym.values())
    s02_raw_48 = s02_oos["debounced_raw"]["48h_max_hold_lb"]
    s02_corr_48 = s02_oos["debounced_corridor_260_800bps"]["48h_max_hold_lb"]
    s02_checks_raw = {
        "data_completeness_ge_99_5pct": D(s02_oos["data_completeness"]) >= L1_MIN_FLOW_COMPLETENESS,
        "causal_invariance_pass": s02_inv_pass,
        "opportunities_ge_30_debounced_48h_raw": s02_raw_48["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
        "active_quarters_ge_4_of_6_raw": (s02_raw_48["active_quarters"] or 0) >= L1_MIN_ACTIVE_QUARTERS,
        "active_symbols_3_of_3_raw": s02_raw_48["active_symbols"] >= L1_MIN_ACTIVE_SYMBOLS,
        "active_14d_blocks_ge_12_raw": s02_raw_48["active_14d_blocks"] >= L1_MIN_ACTIVE_14D_BLOCKS,
        "zero_boundary_violations": s02_oos["boundary_violations"] == 0,
    }
    s02_checks_corridor = {
        "opportunities_ge_30_corridor_260_800bps": s02_corr_48["total"] >= L1_MIN_OPPORTUNITIES_PRAGMATIC,
        "active_quarters_ge_4_of_6_corridor": (s02_corr_48["active_quarters"] or 0) >= L1_MIN_ACTIVE_QUARTERS,
        "active_symbols_3_of_3_corridor": s02_corr_48["active_symbols"] >= L1_MIN_ACTIVE_SYMBOLS,
        "active_14d_blocks_ge_12_corridor": s02_corr_48["active_14d_blocks"] >= L1_MIN_ACTIVE_14D_BLOCKS,
    }
    # Require Goldilocks corridor survival too for viable after-cost alpha (friction < 6% of 1R)
    s02_verdict = (
        "L1_PASS"
        if (all(s02_checks_raw.values()) and all(s02_checks_corridor.values()))
        else "HARD_KILL_AT_0_TRIALS"
    )
    s02_result = {
        "strategy_id": S02_V2_STRATEGY_ID,
        "spec_hash": s02_spec.spec_hash,
        "spec_parameters": dict(s02_spec.parameters),
        "max_hold_hours": s02_cfg.max_hold_hours,
        "causal_invariance": {"passed": s02_inv_pass, "by_symbol": s02_inv_by_sym},
        "oos_contiguous": s02_oos,
        "dev_diagnostic": s02_dev,
        "gate_checks_raw_unfiltered": s02_checks_raw,
        "gate_checks_goldilocks_corridor_260_800bps": s02_checks_corridor,
        "raw_gate_pass": all(s02_checks_raw.values()),
        "corridor_gate_pass": all(s02_checks_corridor.values()),
        "l1_verdict": s02_verdict,
    }

    # --- 2. Candidate A: VOL_COMP_FLOW_RELEASE_V1 ---
    vc_cfg = VolCompFlowReleaseConfig()
    vc_spec = build_vol_comp_flow_release_spec(vc_cfg)
    vc_result = scan_4h_candidate(
        strategy_id=VOL_COMP_STRATEGY_ID,
        spec=vc_spec,
        max_hold_ms=vc_cfg.max_hold_ms,
        h4_window=vc_cfg.required_4h_bars,
        uses_funding=False,
        evaluator=lambda ms: evaluate_vol_comp_flow_release_signal(ms, config=vc_cfg),
        debounce_primary_hours=48,
    )

    # --- 3. Candidate B: CROWDING_EXHAUSTION_SWING_REV_V1 ---
    cr_cfg = CrowdingExhaustionRevConfig()
    cr_spec = build_crowding_exhaustion_rev_spec(cr_cfg)
    cr_result = scan_4h_candidate(
        strategy_id=CROWDING_REV_STRATEGY_ID,
        spec=cr_spec,
        max_hold_ms=cr_cfg.max_hold_ms,
        h4_window=cr_cfg.required_4h_bars,
        uses_funding=True,
        evaluator=lambda ms: evaluate_crowding_exhaustion_rev_signal(ms, config=cr_cfg),
        debounce_primary_hours=48,
    )

    return {
        "schema_version": SCI05_SCHEMA_VERSION,
        "trials_spent": 0,
        "forward_returns_computed": 0,
        "holdout_status": "LOCKED",
        "holdout_reads": 0,
        "oi_rows_read": 0,
        "store_metadata": meta,
        "flow_anchor_oos_raw_count": len(flow_anchor_raw),
        "candidates": {
            S02_V2_STRATEGY_ID: s02_result,
            VOL_COMP_STRATEGY_ID: vc_result,
            CROWDING_REV_STRATEGY_ID: cr_result,
        },
        "summary_verdicts": {
            S02_V2_STRATEGY_ID: s02_result["l1_verdict"],
            VOL_COMP_STRATEGY_ID: vc_result["l1_verdict"],
            CROWDING_REV_STRATEGY_ID: cr_result["l1_verdict"],
        },
    }


@exact
def compute_precut_interval_orthogonality(
    candidate_events: Sequence[tuple[str, int, str]],
    anchor_events: Sequence[tuple[str, int, str]],
    *,
    candidate_max_hold_ms: int,
    anchor_max_hold_ms: int,
    window_ms: int = 24 * HOUR,
) -> dict[str, Any]:
    """Read-only outcome-blind orthogonality vs any anchor (e.g. Crowding #31 or Flow #30).

    Extends ``compute_precut_signal_orthogonality`` with pre-cut holding-interval overlap
    statistics using ONLY ``(symbol, decision_ms, direction)`` triples and fixed
    ``max_hold_ms`` caps (ZERO prices, ZERO forward returns, ZERO outcomes).
    """
    if candidate_max_hold_ms <= 0 or anchor_max_hold_ms <= 0:
        raise ResearchError("candidate_max_hold_ms and anchor_max_hold_ms must be positive")
    base = compute_precut_signal_orthogonality(
        candidate_events, anchor_events, window_ms=window_ms
    )
    n_cand = len(candidate_events)
    if n_cand == 0:
        return {
            **base,
            "hold_window_overlap_any_dir": 0,
            "hold_window_overlap_any_dir_rate": "0.0000",
            "hold_window_overlap_same_dir": 0,
            "hold_window_overlap_same_dir_rate": "0.0000",
            "hold_window_overlap_opp_dir": 0,
            "hold_window_overlap_opp_dir_rate": "0.0000",
        }

    anchor_by_sym: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for sym, a_ts, a_dir in anchor_events:
        anchor_by_sym[sym].append((a_ts, a_ts + anchor_max_hold_ms, a_dir))

    ov_any = 0
    ov_same = 0
    ov_opp = 0
    for sym, c_ts, c_dir in candidate_events:
        c_end = c_ts + candidate_max_hold_ms
        sym_anchors = anchor_by_sym.get(sym, ())
        has_same = any(
            a_dir == c_dir and c_ts < a_end and a_ts < c_end
            for a_ts, a_end, a_dir in sym_anchors
        )
        has_opp = any(
            a_dir != c_dir and c_ts < a_end and a_ts < c_end
            for a_ts, a_end, a_dir in sym_anchors
        )
        if has_same or has_opp:
            ov_any += 1
        if has_same:
            ov_same += 1
        if has_opp:
            ov_opp += 1

    return {
        **base,
        "hold_window_overlap_any_dir": ov_any,
        "hold_window_overlap_any_dir_rate": str((D(ov_any) / D(n_cand)).quantize(D("0.0001"))),
        "hold_window_overlap_same_dir": ov_same,
        "hold_window_overlap_same_dir_rate": str((D(ov_same) / D(n_cand)).quantize(D("0.0001"))),
        "hold_window_overlap_opp_dir": ov_opp,
        "hold_window_overlap_opp_dir_rate": str((D(ov_opp) / D(n_cand)).quantize(D("0.0001"))),
    }
