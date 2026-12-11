"""QUANT v1.5 — Outcome-Blind ``S02-V2-ATR-FLOOR`` 48h Simulator & Matched Control.

Strictly offline engineering, synthetic verification, and outcome-blind pre-cut auditing:
- ``trials_spent = 0`` (``M_global = 31`` unchanged, ``DSR_INCREMENT = 0``)
- ``outcome_prices_read = 0`` (ZERO historical OOS forward returns or parameter tuning)
- ``HOLDOUT = LOCKED`` (``holdout_reads = 0``, ``oi_rows_read = 0``)

Key design invariants:
1. **Immutable Signal Reuse & Zero Mutation of ``s02_v2_comparator.py``:**
   - Treatment arm (``RH1_SWING_SHORT_48H_V2_ATR_FLOOR``) delegates strictly to
     ``evaluate_s02_v2_atr_floor_signal`` with locked ``S02V2CausalStopFloorSpec``
     (``spec_sha256 = 65487ffab3a8514b5bccbe058da3885ca15b48cead29291c27c2b2e73298160e``,
     causal ``d_stop = max(d_stop_structural, 2.0 * ATR_14(4h))`` inside ``[260, 800] bps``,
     ``48h`` hold cap, Router V3 States A/B only).
   - Enforces permanent closure of ``H1 S01`` via ``assert_not_reopening_closed_h1_s01`` and
     explicit Sol Amendment A4 prior WF exposure disclosure.
2. **Matched Control Comparator (``S02_V2_ATR_FLOOR_NO_PULLBACK_CONTROL_V1``, ``0`` Trials):**
   - Retains identical Router V3 States A/B, direction, causal 4H setup structure,
     ``max(d_stop_structural, 2.0 * ATR_14(4h))`` stop floor in ``[260, 800] bps``, staged
     ``50%@1.5R + 50%@2.5R / 48h`` exit geometry, costs, and funding clock, omitting ONLY the
     1H pullback-bar requirement (isolating the incremental value of the 1H pullback-reclaim
     entry trigger within identical V3 A/B regimes).
3. **S2-F01 / S2-F02 / S2-F03 Integration:**
   - Uses parameterized ``build_trial32_daily_mtm_series`` with
     ``S02_V2_ATR_FLOOR_EXIT_TAXONOMY`` (exact partial-exit unrealized MTM, midnight close-phase
     & funding attribution, fail-closed MTM conservation ``<= 1e-12``).
   - Uses ``OutcomeBlindSQLiteGuard`` (live SQLite authorizer & audited cursor) for any
     pre-cut blind signal audit.
   - Uses seal-verified ``PrimaryNativeDsrPool`` via ``build_trial32_daily_marked_sharpe_summary``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_research.strategy_lab.regime_router_v2 import Direction
from quant_research.strategy_lab.regime_router_v3 import WARMUP_V3, RegimeStateV3

from ._common import HOUR, ZERO, D, ResearchError, decimal, exact
from .baseline_b2 import InstrumentModel
from .causal import atr_series, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill
from .crowding_exhaustion_rev import (
    CROWDING_FUNDING_EXIT_PRIORITY_V2,
    DEFAULT_COST_BASIS,
    ChronologicalFundingCursor,
    DailyMtmRow,
    instrument_for_symbol,
)
from .data_store import MarketTape, _decode
from .dsr_summary_backfill import (
    AuxiliarySensitivityDsrPool,
    PrimaryNativeDsrPool,
)
from .flow_vol_trend import (
    DEFAULT_DEV_SQLITE_PATH,
    FLOW_TREND_UNIVERSE,
    HOLDOUT_START_MS,
    WARMUP_START_MS,
    WIDTH_5M,
    SwingMacroContiguousPlan,
    _check_causal_visibility,
    _is_contiguous_tail,
    _open_readonly_dev_sqlite,
    evaluate_router_v3_state,
    swing_macro_contiguous_plan,
    verify_swing_macro_entry_boundary,
)
from .interfaces import StrategySpec
from .records import Funding, Kline, MarketSlice
from .s02_v2_comparator import (
    S02_V2_ATR_FLOOR_CORRIDOR_MAX_BPS,
    S02_V2_ATR_FLOOR_CORRIDOR_MIN_BPS,
    S02_V2_ATR_FLOOR_MULT_4H,
    S02_V2_ATR_FLOOR_PERIOD_4H,
    S02_V2_ATR_FLOOR_STRATEGY_ID,
    S02_V2_HORIZON_HOURS,
    PriorExposureDisclosure,
    S02V2CausalStopFloorSpec,
    assert_not_reopening_closed_h1_s01,
    build_s02_v2_causal_stop_floor_spec,
)
from .sci05_alpha_candidates import (
    S02_V2_ADMITTED_STATES,
    WIDTH_1H,
    CandidateSignalEvaluation,
    _debounce_event_dicts,
    _summarize_stops,
    _verify_candidate_causal_invariance,
)
from .simulator import CONSERVATIVE_STOP_FIRST, SimulationDataGap
from .trial32_candidate_prep import (
    S02_V2_ATR_FLOOR_EXIT_TAXONOMY,
    TRIAL32_BASE_COSTS,
    OutcomeBlindSQLiteGuard,
    build_trial32_daily_marked_sharpe_summary,
    build_trial32_daily_mtm_series,
    evaluate_s02_v2_atr_floor_signal,
)
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Identity, Governance & Locked Staged-Exit Constants (Zero Outcome Tuning)
# ---------------------------------------------------------------------------

S02_ATR_FLOOR_SIM_SCHEMA_VERSION = "QUANT_RESEARCH_S02_V2_ATR_FLOOR_SIM_V1"
S02_ATR_FLOOR_CONTROL_ID = "S02_V2_ATR_FLOOR_NO_PULLBACK_CONTROL_V1"
S02_ATR_FLOOR_SIM_VERSION = "1"
S02_ATR_FLOOR_EXIT_MODE = "SWING_SHORT_STAGED_48H_ATR_FLOOR_V1"
S02_ATR_FLOOR_LOCKED_SPEC_SHA256 = (
    "65487ffab3a8514b5bccbe058da3885ca15b48cead29291c27c2b2e73298160e"
)

# Canonical SWING_SHORT_SPEC staged target multiples (multi_horizon_strategies.py:29)
S02_DEFAULT_ENTRY_DELAY_BARS = 1
S02_DEFAULT_TP1_R_MULT = D("1.5")
S02_DEFAULT_TP2_R_MULT = D("2.5")
S02_DEFAULT_TP1_CLOSE_FRACTION = D("0.50")

_DEFAULT_UNIT_RISK_USDT = D("100")
_DEFAULT_FUNDING_MULT = D("1")
_DEFAULT_INITIAL_EQUITY_R = D("100")
_DEFAULT_CONSERVATION_TOL = D("1e-12")


def s02_v2_atr_floor_contiguous_plan(
    *, max_hold_hours: int = S02_V2_HORIZON_HOURS
) -> SwingMacroContiguousPlan:
    """Return canonical ``SWING_MACRO_CONTIGUOUS`` plan with ``48h`` symmetric outer-wall purge."""
    if type(max_hold_hours) is not int or max_hold_hours <= 0:
        raise ResearchError("max_hold_hours must be a positive integer")
    return swing_macro_contiguous_plan(max_hold_ms=max_hold_hours * HOUR)


# ---------------------------------------------------------------------------
# Immutable Simulator Config & Canonical Specs (Treatment + Matched Control)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class S02V2AtrFloorSimConfig:
    """Complete immutable config for ``S02-V2-ATR-FLOOR`` 48h simulator & matched control."""

    atr_period_4h: int = S02_V2_ATR_FLOOR_PERIOD_4H
    atr_floor_mult: Decimal = S02_V2_ATR_FLOOR_MULT_4H
    stop_corridor_min_bps: Decimal = S02_V2_ATR_FLOOR_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = S02_V2_ATR_FLOOR_CORRIDOR_MAX_BPS
    max_hold_hours: int = S02_V2_HORIZON_HOURS

    # Matched comparator switch (False omits 1H pullback-bar requirement ONLY)
    enable_1h_pullback_reclaim_filter: bool = True

    # Execution & staged exit parameters (locked to SWING_SHORT_SPEC 1.5R / 2.5R)
    entry_delay_bars: int = S02_DEFAULT_ENTRY_DELAY_BARS
    tp1_r_mult: Decimal = S02_DEFAULT_TP1_R_MULT
    tp2_r_mult: Decimal = S02_DEFAULT_TP2_R_MULT
    tp1_close_fraction: Decimal = S02_DEFAULT_TP1_CLOSE_FRACTION
    intrabar_policy: str = CONSERVATIVE_STOP_FIRST

    def __post_init__(self) -> None:
        _ = self.to_floor_spec()
        if type(self.enable_1h_pullback_reclaim_filter) is not bool:
            raise ResearchError("enable_1h_pullback_reclaim_filter must be a bool")
        if type(self.entry_delay_bars) is not int or self.entry_delay_bars not in {0, 1, 2}:
            raise ResearchError("entry_delay_bars must be 0, 1, or 2 (5m bars)")
        for field_name in ("tp1_r_mult", "tp2_r_mult", "tp1_close_fraction"):
            object.__setattr__(self, field_name, decimal(getattr(self, field_name)))
        if not (ZERO < self.tp1_r_mult < self.tp2_r_mult):
            raise ResearchError("Must satisfy 0 < tp1_r_mult < tp2_r_mult")
        if not (ZERO < self.tp1_close_fraction < D("1")):
            raise ResearchError("tp1_close_fraction must lie strictly in (0, 1)")
        if self.intrabar_policy != CONSERVATIVE_STOP_FIRST:
            raise ResearchError("Only CONSERVATIVE_STOP_FIRST intrabar precedence is supported")

    def to_floor_spec(self) -> S02V2CausalStopFloorSpec:
        return S02V2CausalStopFloorSpec(
            atr_period_4h=self.atr_period_4h,
            atr_floor_mult=self.atr_floor_mult,
            stop_corridor_min_bps=self.stop_corridor_min_bps,
            stop_corridor_max_bps=self.stop_corridor_max_bps,
            max_hold_hours=self.max_hold_hours,
        )

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def strategy_id(self) -> str:
        sid = (
            S02_V2_ATR_FLOOR_STRATEGY_ID
            if self.enable_1h_pullback_reclaim_filter
            else S02_ATR_FLOOR_CONTROL_ID
        )
        assert_not_reopening_closed_h1_s01(sid)
        return sid

    @property
    def signal_spec_hash(self) -> str:
        return build_s02_v2_atr_floor_signal_spec(self).spec_hash


def build_s02_v2_atr_floor_signal_spec(
    config: S02V2AtrFloorSimConfig | None = None,
) -> StrategySpec:
    """Build canonical entry-signal ``StrategySpec`` for treatment or matched control."""
    cfg = config or S02V2AtrFloorSimConfig()
    floor_meta = build_s02_v2_causal_stop_floor_spec(cfg.to_floor_spec())
    if cfg.enable_1h_pullback_reclaim_filter:
        return StrategySpec(
            strategy_id=S02_V2_ATR_FLOOR_STRATEGY_ID,
            version=S02_ATR_FLOOR_SIM_VERSION,
            regime="ROUTER_V3_STATES_A_AND_B_ONLY",
            factors=(
                "SWING_4H_SETUP_1H_PULLBACK_RECLAIM_V1",
                "CAUSAL_4H_ATR_2_0X_STOP_FLOOR_V1",
            ),
            entry="RH1_SWING_SHORT_48H_V2_ATR_FLOOR_ENTRY",
            exit=S02_ATR_FLOOR_EXIT_MODE,
            parameters={
                "atr_period_4h": cfg.atr_period_4h,
                "atr_floor_mult": cfg.atr_floor_mult,
                "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
                "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
                "max_hold_hours": cfg.max_hold_hours,
                "floor_spec_sha256": floor_meta["spec_sha256"],
                "enable_1h_pullback_reclaim_filter": True,
            },
            warmup_bars={"1d": WARMUP_V3, "4h": WARMUP_V3, "1h": 4},
        )
    return StrategySpec(
        strategy_id=S02_ATR_FLOOR_CONTROL_ID,
        version=S02_ATR_FLOOR_SIM_VERSION,
        regime="ROUTER_V3_STATES_A_AND_B_ONLY",
        factors=(
            "SWING_4H_SETUP_1H_DIRECTIONAL_CLOSE_CONTROL_V1",
            "CAUSAL_4H_ATR_2_0X_STOP_FLOOR_V1",
        ),
        entry="S02_V2_ATR_FLOOR_NO_PULLBACK_CONTROL_ENTRY",
        exit=S02_ATR_FLOOR_EXIT_MODE,
        parameters={
            "atr_period_4h": cfg.atr_period_4h,
            "atr_floor_mult": cfg.atr_floor_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "floor_spec_sha256": floor_meta["spec_sha256"],
            "enable_1h_pullback_reclaim_filter": False,
        },
        warmup_bars={"1d": WARMUP_V3, "4h": WARMUP_V3, "1h": 4},
    )


def build_s02_v2_atr_floor_sim_spec(
    config: S02V2AtrFloorSimConfig | None = None,
) -> StrategySpec:
    """Build complete immutable simulator ``StrategySpec`` covering entry, floor, and staged exit."""
    cfg = config or S02V2AtrFloorSimConfig()
    floor_meta = build_s02_v2_causal_stop_floor_spec(cfg.to_floor_spec())
    sig_spec = build_s02_v2_atr_floor_signal_spec(cfg)
    return StrategySpec(
        strategy_id=cfg.strategy_id,
        version=S02_ATR_FLOOR_SIM_VERSION,
        regime="ROUTER_V3_STATES_A_AND_B_ONLY",
        factors=sig_spec.factors,
        entry=sig_spec.entry,
        exit=S02_ATR_FLOOR_EXIT_MODE,
        parameters={
            "atr_period_4h": cfg.atr_period_4h,
            "atr_floor_mult": cfg.atr_floor_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "enable_1h_pullback_reclaim_filter": cfg.enable_1h_pullback_reclaim_filter,
            "entry_delay_bars": cfg.entry_delay_bars,
            "tp1_r_mult": cfg.tp1_r_mult,
            "tp2_r_mult": cfg.tp2_r_mult,
            "tp1_close_fraction": cfg.tp1_close_fraction,
            "intrabar_policy": cfg.intrabar_policy,
            "funding_exit_priority": CROWDING_FUNDING_EXIT_PRIORITY_V2,
            "floor_spec_sha256": floor_meta["spec_sha256"],
            "signal_spec_hash": sig_spec.spec_hash,
        },
        warmup_bars={"1d": WARMUP_V3, "4h": WARMUP_V3, "1h": 4},
    )


def build_s02_v2_atr_floor_matched_control_config(
    treatment_config: S02V2AtrFloorSimConfig | None = None,
) -> S02V2AtrFloorSimConfig:
    """Return matched control omitting ONLY the 1H pullback-bar requirement (``0`` trials)."""
    cfg = treatment_config or S02V2AtrFloorSimConfig()
    return S02V2AtrFloorSimConfig(
        atr_period_4h=cfg.atr_period_4h,
        atr_floor_mult=cfg.atr_floor_mult,
        stop_corridor_min_bps=cfg.stop_corridor_min_bps,
        stop_corridor_max_bps=cfg.stop_corridor_max_bps,
        max_hold_hours=cfg.max_hold_hours,
        enable_1h_pullback_reclaim_filter=False,
        entry_delay_bars=cfg.entry_delay_bars,
        tp1_r_mult=cfg.tp1_r_mult,
        tp2_r_mult=cfg.tp2_r_mult,
        tp1_close_fraction=cfg.tp1_close_fraction,
        intrabar_policy=cfg.intrabar_policy,
    )


# ---------------------------------------------------------------------------
# Causal Entry Evaluation (Treatment Reuse + Matched No-Pullback Control)
# ---------------------------------------------------------------------------


@exact
def evaluate_s02_v2_atr_floor_entry(
    market: MarketSlice,
    *,
    config: S02V2AtrFloorSimConfig | None = None,
) -> CandidateSignalEvaluation:
    """Evaluate treatment (locked ``evaluate_s02_v2_atr_floor_signal``) or matched control."""
    cfg = config or S02V2AtrFloorSimConfig()
    if cfg.enable_1h_pullback_reclaim_filter:
        return evaluate_s02_v2_atr_floor_signal(market, floor_spec=cfg.to_floor_spec())

    # Matched Control: identical Router V3 States A/B, direction, causal 4H setup structure,
    # and max(d_stop_structural, 2.0 * ATR_14(4h)) corridor; omits ONLY the 1H pullback bar.
    decision_ms = market.decision_ms
    if decision_ms % WIDTH_1H != 0:
        return CandidateSignalEvaluation(
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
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
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_WARMUP",),
            router_v3_state=RegimeStateV3.INSUFFICIENT_WARMUP.value,
        )
    if not _is_contiguous_tail(bars_1h[-2:], decision_ms, WIDTH_1H):
        return CandidateSignalEvaluation(
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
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
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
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
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("ROUTER_V3_DIRECTION_UNKNOWN",),
            router_v3_state=v3_snap.state.value,
            close_price=bars_1h[-1].close,
        )

    trigger = bars_1h[-1]
    setup = tuple(b for b in bars_4h[-4:] if b.close_ms <= trigger.open_ms)[-3:]
    if len(setup) != 3:
        return CandidateSignalEvaluation(
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("INSUFFICIENT_CAUSAL_4H_SETUP",),
            router_v3_state=v3_snap.state.value,
            close_price=trigger.close,
        )

    sign = 1 if v3_snap.direction == Direction.UP else -1
    direction = "LONG" if sign == 1 else "SHORT"
    if sign == 1:
        setup_close = setup[-1].close
        structure_stop = min(b.low for b in setup)
        dir_break = trigger.close > max(setup_close, trigger.open)
        stop_intact = trigger.low > structure_stop
        d_stop_struct = trigger.close - structure_stop
    else:
        setup_close = setup[-1].close
        structure_stop = max(b.high for b in setup)
        dir_break = trigger.close < min(setup_close, trigger.open)
        stop_intact = trigger.high < structure_stop
        d_stop_struct = structure_stop - trigger.close

    if not (dir_break and stop_intact and d_stop_struct > ZERO):
        return CandidateSignalEvaluation(
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=None,
            reasons=("NO_1H_DIRECTIONAL_CONTINUATION_CLOSE",),
            router_v3_state=v3_snap.state.value,
            close_price=trigger.close,
        )

    atr_curr = atr_series(bars_4h[-WARMUP_V3:], cfg.atr_period_4h)[-1]
    if atr_curr <= ZERO or trigger.close <= ZERO:
        return CandidateSignalEvaluation(
            strategy_id=S02_ATR_FLOOR_CONTROL_ID,
            symbol=market.symbol,
            decision_ms=decision_ms,
            eligible=False,
            direction=direction,
            reasons=("NON_POSITIVE_ATR_4H",),
            router_v3_state=v3_snap.state.value,
            close_price=trigger.close,
        )

    floored_stop_price = max(d_stop_struct, cfg.atr_floor_mult * atr_curr)
    floored_stop_bps = (floored_stop_price / trigger.close) * BPS
    passed_corridor = cfg.stop_corridor_min_bps <= floored_stop_bps <= cfg.stop_corridor_max_bps
    reasons: list[str] = []
    if not passed_corridor:
        if floored_stop_bps < cfg.stop_corridor_min_bps:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_TIGHT")
        else:
            reasons.append("VETO_OUT_OF_BOUNDS_STOP_TOO_WIDE")

    return CandidateSignalEvaluation(
        strategy_id=S02_ATR_FLOOR_CONTROL_ID,
        symbol=market.symbol,
        decision_ms=decision_ms,
        eligible=len(reasons) == 0,
        direction=direction,
        reasons=tuple(reasons),
        router_v3_state=v3_snap.state.value,
        close_price=trigger.close,
        d_stop_price=floored_stop_price,
        d_stop_bps=floored_stop_bps,
        passed_core_rules_before_corridor=True,
        passed_stop_corridor=passed_corridor,
    )


# ---------------------------------------------------------------------------
# Staged 48h Single-Symbol Causal Simulator (Unthrottled 1.0R)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SimulatedS02AtrFloorTrade:
    """Completed unthrottled ``1.0R`` staged-exit trade compatible with ``build_trial32_daily_mtm_series``."""

    strategy_id: str
    symbol: str
    direction: str
    exit_mode: str
    decision_ms: int
    entry_ms: int
    exit_ms: int
    entry_price: Decimal
    initial_stop_price: Decimal
    tp1_price: Decimal
    tp2_price: Decimal
    risk_per_base: Decimal
    initial_quantity: Decimal
    tp1_filled: bool
    fills: tuple[Fill, ...]
    funding: tuple[FundingCashflow, ...]
    exit_reason: str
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


@dataclass(frozen=True, slots=True)
class S02AtrFloorSimulationResult:
    """Single-symbol deterministic 48h replay output for treatment or matched control."""

    strategy_id: str
    spec_hash: str
    signal_spec_hash: str
    symbol: str
    exit_mode: str
    trades: tuple[SimulatedS02AtrFloorTrade, ...]
    signals_evaluated: int
    signals_eligible: int
    suppressed_while_open: int
    ambiguous_intrabar_count: int
    tp1_partial_hits: int
    window_end_exits: int
    boundary_violations: int
    funding_events_charged: int
    funding_proxy_events: int
    unit_risk_usdt: Decimal


class S02V2AtrFloorSimulator:
    """Standalone causal 48h staged-exit simulator for ``S02-V2-ATR-FLOOR`` & matched control.

    Bar precedence (1:1 parity with ``FLOW`` V2 / Trial #31 / ``VOL_COMP``):
    1. ``NEXT_OPEN_GAP_STOP`` (``HARD_GAP_STOP`` on all remaining ``qty_open``)
    2. ``DEFERRED_OPEN_AND_INTERIOR_FUNDING`` (``through_ms = bar.close_ms - 1``, charged on
       exact current ``qty_open`` so post-TP1 funding reflects the reduced 50% size)
    3. ``INTRABAR_STOP_FIRST`` (``CONSERVATIVE_STOP_FIRST`` — if stop AND TP1/TP2 trigger on
       the same 5m bar, stop closes ALL remaining ``qty_open`` and sets ``ambiguous_intrabar_hit``)
    4. ``INTRABAR_STAGED_TARGETS`` (``TARGET_TP1_1_5R`` closes 50% on first hit; ``TARGET_TP2_2_5R``
       closes remaining 50%; if both crossed on a clean non-stop bar, fills both sequentially)
    5. ``TIME_EXIT_48H`` / ``WINDOW_END`` (posts exact-close funding ``through_ms = bar.close_ms``
       before liquidating remaining ``qty_open`` at bar close).
    """

    def __init__(
        self,
        *,
        config: S02V2AtrFloorSimConfig | None = None,
        cost: CostModel = TRIAL32_BASE_COSTS,
        instrument: InstrumentModel | None = None,
        unit_risk_usdt: Decimal = _DEFAULT_UNIT_RISK_USDT,
        funding_multiplier: Decimal = _DEFAULT_FUNDING_MULT,
        adverse_funding_only: bool = False,
    ) -> None:
        self.config = config or S02V2AtrFloorSimConfig()
        self.spec = build_s02_v2_atr_floor_sim_spec(self.config)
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
    ) -> S02AtrFloorSimulationResult:
        """Simulate deterministically on a ``MarketTape`` inside ``entry_window``/``outer_window``."""
        if entry_window.start_ms < outer_window.start_ms or entry_window.end_ms > outer_window.end_ms:
            raise ResearchError("entry_window must lie inside outer_window")
        if entry_window.end_ms + self.config.max_hold_ms > outer_window.end_ms:
            raise ResearchError(
                "entry_window.end_ms + max_hold_ms exceeds outer_window.end_ms (purge violation)"
            )

        instrument = self.instrument_override or instrument_for_symbol(tape.symbol)
        bars_5m = tape.bars.get("5m", ())
        bars_1h = tape.bars.get("1h", ())
        bars_4h = tape.bars.get("4h", ())
        bars_1d = tape.bars.get("1d", ())
        if not bars_5m or not bars_1h or not bars_4h:
            raise SimulationDataGap("Missing 5m, 1h, or 4h bars on tape")

        m5_by_open: dict[int, Kline] = {bar.open_ms: bar for bar in bars_5m}
        m5_by_close: dict[int, Kline] = {bar.close_ms: bar for bar in bars_5m}
        h4_closes = [bar.close_ms for bar in bars_4h]
        d1_closes = [bar.close_ms for bar in bars_1d]
        funding_rows = tuple(tape.funding)

        trades: list[SimulatedS02AtrFloorTrade] = []
        signals_evaluated = 0
        signals_eligible = 0
        suppressed_while_open = 0
        ambiguous_intrabar_count = 0
        tp1_partial_hits = 0
        window_end_exits = 0
        boundary_violations = 0
        funding_events_charged = 0
        funding_proxy_events = 0
        busy_until_ms = 0

        for h1_idx, h1_bar in enumerate(bars_1h):
            decision_ms = h1_bar.close_ms
            if decision_ms < entry_window.start_ms:
                continue
            if decision_ms >= entry_window.end_ms:
                break

            d1_end = bisect_right(d1_closes, decision_ms)
            h4_end = bisect_right(h4_closes, decision_ms)
            slice_bars = {
                "1d": bars_1d[max(0, d1_end - WARMUP_V3) : d1_end],
                "4h": bars_4h[max(0, h4_end - WARMUP_V3) : h4_end],
                "1h": bars_1h[max(0, h1_idx - 3) : h1_idx + 1],
            }
            market = MarketSlice(tape.symbol, decision_ms, slice_bars)
            signals_evaluated += 1
            ev = evaluate_s02_v2_atr_floor_entry(market, config=self.config)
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
                instrument=instrument,
                m5_by_open=m5_by_open,
                funding_rows=funding_rows,
                outer_end_ms=outer_window.end_ms,
            )
            if trade.ambiguous_intrabar_hit:
                ambiguous_intrabar_count += 1
            if trade.tp1_filled:
                tp1_partial_hits += 1
            if trade.exit_reason == "WINDOW_END":
                window_end_exits += 1
            funding_events_charged += len(trade.funding)
            funding_proxy_events += sum(
                1 for fc in trade.funding if fc.mark_basis != "ARCHIVED_MARK"
            )
            trades.append(trade)
            busy_until_ms = trade.exit_ms

        return S02AtrFloorSimulationResult(
            strategy_id=self.config.strategy_id,
            spec_hash=self.spec.spec_hash,
            signal_spec_hash=self.config.signal_spec_hash,
            symbol=tape.symbol,
            exit_mode=S02_ATR_FLOOR_EXIT_MODE,
            trades=tuple(trades),
            signals_evaluated=signals_evaluated,
            signals_eligible=signals_eligible,
            suppressed_while_open=suppressed_while_open,
            ambiguous_intrabar_count=ambiguous_intrabar_count,
            tp1_partial_hits=tp1_partial_hits,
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
        instrument: InstrumentModel,
        m5_by_open: Mapping[int, Kline],
        funding_rows: Sequence[Funding],
        outer_end_ms: int,
    ) -> SimulatedS02AtrFloorTrade:
        sign = 1 if direction == "LONG" else -1
        entry_ms = entry_bar.open_ms
        max_exit_ms = min(entry_ms + self.config.max_hold_ms, outer_end_ms)

        raw_stop = entry_bar.open - sign * d_stop_price
        initial_stop = round_grid(raw_stop, instrument.tick, up=(sign < 0))
        raw_risk = sign * (entry_bar.open - initial_stop)
        if initial_stop <= ZERO or raw_risk <= ZERO:
            raise ResearchError("Invalid initial stop geometry in S02V2AtrFloorSimulator")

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

        # Anchor stop & staged TP1 (1.5R) / TP2 (2.5R) strictly to modeled entry_fill.price
        stop_price = round_grid(entry_fill.price - sign * d_stop_price, instrument.tick, up=(sign < 0))
        risk_per_base = sign * (entry_fill.price - stop_price)
        if stop_price <= ZERO or risk_per_base <= ZERO:
            raise ResearchError("Invalid anchored stop geometry in S02V2AtrFloorSimulator")
        tp1_price = round_grid(
            entry_fill.price + sign * self.config.tp1_r_mult * risk_per_base,
            instrument.tick,
            up=(sign < 0),
        )
        tp2_price = round_grid(
            entry_fill.price + sign * self.config.tp2_r_mult * risk_per_base,
            instrument.tick,
            up=(sign < 0),
        )
        if not (sign * entry_fill.price < sign * tp1_price < sign * tp2_price):
            raise ResearchError("Invalid staged target ordering in S02V2AtrFloorSimulator")

        # Staged TP1 quantity (rounded down to lot_step; must leave >= minimum_quantity if split)
        raw_tp1_qty = round_grid(
            qty_init * self.config.tp1_close_fraction, instrument.lot_step, up=False
        )
        tp1_qty = (
            raw_tp1_qty
            if (raw_tp1_qty >= instrument.minimum_quantity and qty_init - raw_tp1_qty >= instrument.minimum_quantity)
            else ZERO
        )

        fills: list[Fill] = [entry_fill]
        fundings: list[FundingCashflow] = []
        cursor = ChronologicalFundingCursor(funding_rows, start_ts=entry_ms)

        qty_open = qty_init
        tp1_done = tp1_qty == ZERO
        tp1_filled = False
        watermark = entry_fill.price
        worst_price = entry_fill.price
        ambiguous_hit = False
        exit_reason = "TIME_EXIT_48H"
        exit_ms = max_exit_ms
        last_closed_price: Decimal | None = prior_5m_close

        curr_open_ms = entry_ms
        is_entry_bar = True
        while qty_open > ZERO:
            bar = m5_by_open.get(curr_open_ms)
            if bar is None:
                raise SimulationDataGap(
                    f"Missing 5m execution bar at {curr_open_ms} for {symbol} during open trade"
                )

            # 1. Next-open gap stop check
            if not is_entry_bar:
                gapped_stop = (bar.open <= stop_price) if sign > 0 else (bar.open >= stop_price)
                if gapped_stop:
                    fills.append(
                        fill(
                            self.cost,
                            time_ms=bar.open_ms,
                            sign=sign,
                            quantity=qty_open,
                            reference_price=bar.open,
                            reason="HARD_GAP_STOP",
                        )
                    )
                    qty_open = ZERO
                    exit_reason = "HARD_GAP_STOP"
                    exit_ms = bar.open_ms
                    worst_price = (
                        min(worst_price, bar.open) if sign > 0 else max(worst_price, bar.open)
                    )
                    break

            # 2. Deferred open + strictly interior funding crossings on exact current qty_open
            fundings.extend(
                cursor.collect_crossing(
                    bar.close_ms - 1,
                    include_upper_boundary=True,
                    sign=sign,
                    quantity=qty_open,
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
                hit_tp1 = (not is_entry_bar) and (not tp1_done) and bar.high >= tp1_price
                hit_tp2 = (not is_entry_bar) and bar.high >= tp2_price
            else:
                watermark = min(watermark, bar.low)
                worst_price = max(worst_price, bar.high)
                hit_stop = bar.high >= stop_price
                hit_tp1 = (not is_entry_bar) and (not tp1_done) and bar.low <= tp1_price
                hit_tp2 = (not is_entry_bar) and bar.low <= tp2_price

            # 3. CONSERVATIVE_STOP_FIRST precedence on same-bar ambiguity
            if hit_stop and (hit_tp1 or hit_tp2):
                ambiguous_hit = True
            if hit_stop:
                fills.append(
                    fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=qty_open,
                        reference_price=stop_price,
                        reason="HARD_STOP",
                    )
                )
                qty_open = ZERO
                exit_reason = "HARD_STOP"
                exit_ms = bar.close_ms
                break

            # 4. Staged targets (TP1 50% @ 1.5R, TP2 remaining 50% @ 2.5R)
            if hit_tp1 and tp1_qty > ZERO:
                fills.append(
                    fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=tp1_qty,
                        reference_price=tp1_price,
                        reason="TARGET_TP1_1_5R",
                        target=True,
                    )
                )
                qty_open -= tp1_qty
                tp1_done = True
                tp1_filled = True
            if hit_tp2 and qty_open > ZERO:
                fills.append(
                    fill(
                        self.cost,
                        time_ms=bar.close_ms,
                        sign=sign,
                        quantity=qty_open,
                        reference_price=tp2_price,
                        reason="TARGET_TP2_2_5R",
                        target=True,
                    )
                )
                qty_open = ZERO
                exit_reason = "TARGET_TP2_2_5R"
                exit_ms = bar.close_ms
                break

            last_closed_price = bar.close

            # 5. Time exit / outer boundary exit (collect exact-close funding before liquidation)
            if bar.close_ms >= max_exit_ms:
                fundings.extend(
                    cursor.collect_crossing(
                        bar.close_ms,
                        include_upper_boundary=True,
                        sign=sign,
                        quantity=qty_open,
                        last_closed_price=last_closed_price,
                        funding_multiplier=self.funding_multiplier,
                        adverse_funding_only=self.adverse_funding_only,
                    )
                )
                reason = (
                    "TIME_EXIT_48H"
                    if bar.close_ms >= entry_ms + self.config.max_hold_ms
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

        return SimulatedS02AtrFloorTrade(
            strategy_id=self.config.strategy_id,
            symbol=symbol,
            direction=direction,
            exit_mode=S02_ATR_FLOOR_EXIT_MODE,
            decision_ms=decision_ms,
            entry_ms=entry_ms,
            exit_ms=exit_ms,
            entry_price=entry_fill.price,
            initial_stop_price=stop_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            risk_per_base=risk_per_base,
            initial_quantity=qty_init,
            tp1_filled=tp1_filled,
            fills=tuple(fills),
            funding=tuple(fundings),
            exit_reason=exit_reason,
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
        )


# ---------------------------------------------------------------------------
# S2-F01 / S2-F03 Daily MTM & Bound Sharpe Summary Wrappers
# ---------------------------------------------------------------------------


@exact
def build_s02_v2_atr_floor_daily_mtm_series(
    results_by_symbol: Mapping[str, S02AtrFloorSimulationResult],
    tapes_by_symbol: Mapping[str, MarketTape],
    *,
    outer_window: Window,
    initial_equity_r: Decimal = _DEFAULT_INITIAL_EQUITY_R,
    required_symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
    conservation_tol: Decimal = _DEFAULT_CONSERVATION_TOL,
) -> tuple[DailyMtmRow, ...]:
    """Build exact equal-risk daily MTM series using ``S02_V2_ATR_FLOOR_EXIT_TAXONOMY`` (S2-F01)."""
    return build_trial32_daily_mtm_series(
        results_by_symbol,
        tapes_by_symbol,
        outer_window=outer_window,
        exit_taxonomy=S02_V2_ATR_FLOOR_EXIT_TAXONOMY,
        initial_equity_r=initial_equity_r,
        required_symbols=required_symbols,
        conservation_tol=conservation_tol,
    )


@exact
def build_s02_v2_atr_floor_daily_marked_sharpe_summary(
    series: Sequence[DailyMtmRow],
    *,
    config: S02V2AtrFloorSimConfig | None = None,
    outer_window: Window,
    entry_window: Window,
    study_id: str = "S02_V2_ATR_FLOOR_STAGE2A",
    partition: str = "OOS_CONTIGUOUS",
    cost_basis: str = DEFAULT_COST_BASIS,
    trial_number: int | None = 32,
    m_global_after: int | None = 32,
    initial_equity_r: Decimal = _DEFAULT_INITIAL_EQUITY_R,
    primary_native_pool: PrimaryNativeDsrPool | None = None,
    sensitivity_pool: AuxiliarySensitivityDsrPool | None = None,
) -> dict[str, Any]:
    """Build seal-bound V1 daily marked Sharpe summary with explicit Sol A4 exposure disclosure."""
    cfg = config or S02V2AtrFloorSimConfig()
    ctrl_cfg = build_s02_v2_atr_floor_matched_control_config(cfg)
    disclosure = PriorExposureDisclosure(
        study_id="S02-V2-ATR-FLOOR",
        prior_m_global_baseline=31,
    )
    summary = build_trial32_daily_marked_sharpe_summary(
        series,
        outer_window=outer_window,
        entry_window=entry_window,
        study_id=study_id,
        partition=partition,
        cost_basis=cost_basis,
        trial_number=trial_number,
        m_global_after=m_global_after,
        initial_equity_r=initial_equity_r,
        primary_native_pool=primary_native_pool,
        sensitivity_pool=sensitivity_pool,
        strategy_id_override=cfg.strategy_id,
        spec_hash_override=build_s02_v2_atr_floor_sim_spec(cfg).spec_hash,
        signal_spec_hash_override=cfg.signal_spec_hash,
        matched_comparator_spec_hash_override=build_s02_v2_atr_floor_sim_spec(ctrl_cfg).spec_hash,
        matched_comparator_signal_spec_hash_override=ctrl_cfg.signal_spec_hash,
    )
    summary["sol_a4_prior_exposure_disclosure"] = {
        "study_id": disclosure.study_id,
        "prior_wf_exposure": disclosure.prior_wf_exposure,
        "prior_m_global_baseline": disclosure.prior_m_global_baseline,
        "closed_h1_s01_status": disclosure.closed_h1_s01_status,
        "holdout_status": disclosure.holdout_status,
    }
    return summary


# ---------------------------------------------------------------------------
# S2-F02 Audited Outcome-Blind Control vs Treatment Pre-Cut Audit (0 Returns)
# ---------------------------------------------------------------------------


@exact
def run_s02_v2_atr_floor_outcome_blind_audit(
    sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
) -> dict[str, Any]:
    """Run ``OutcomeBlindSQLiteGuard``-audited pre-cut breadth check for treatment & control."""
    guard_research_window(WARMUP_START_MS, HOLDOUT_START_MS)
    # Validate DEV_ONLY metadata, close the check handle, and query exclusively through
    # OutcomeBlindSQLiteGuard's self-owned immutable read-only connection (S2-F02).
    meta_conn, meta = _open_readonly_dev_sqlite(Path(sqlite_path))
    meta_conn.close()
    with OutcomeBlindSQLiteGuard(
        Path(sqlite_path), max_allowed_ms=HOLDOUT_START_MS, strict_less_than_cut=True
    ) as sql_guard:
        bars_1d_by_sym: dict[str, tuple[Kline, ...]] = {}
        bars_4h_by_sym: dict[str, tuple[Kline, ...]] = {}
        bars_1h_by_sym: dict[str, tuple[Kline, ...]] = {}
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
        sql_provenance = sql_guard.provenance_report()

    plan = s02_v2_atr_floor_contiguous_plan()
    trt_cfg = S02V2AtrFloorSimConfig(enable_1h_pullback_reclaim_filter=True)
    ctl_cfg = build_s02_v2_atr_floor_matched_control_config(trt_cfg)

    arms_out: dict[str, Any] = {}
    for arm_cfg in (trt_cfg, ctl_cfg):
        part_res: dict[str, Any] = {}
        for part_name, entry_win in (
            ("OOS", plan.oos_entry_window),
            ("DEV", plan.dev_entry_window),
        ):
            elig_events: list[dict[str, Any]] = []
            core_cnt = 0
            stops_elig: list[Decimal] = []
            for sym in FLOW_TREND_UNIVERSE:
                b1d = bars_1d_by_sym[sym]
                b4h = bars_4h_by_sym[sym]
                b1h = bars_1h_by_sym[sym]
                d1_closes = [b.close_ms for b in b1d]
                h4_closes = [b.close_ms for b in b4h]
                for idx, bar in enumerate(b1h):
                    d_ms = bar.close_ms
                    if d_ms < entry_win.start_ms or d_ms >= entry_win.end_ms:
                        continue
                    if not verify_swing_macro_entry_boundary(
                        d_ms, partition=part_name, max_hold_ms=arm_cfg.max_hold_ms, plan=plan
                    ):
                        raise ResearchError(f"Boundary violation at {d_ms} in {part_name}")
                    d1_end = bisect_right(d1_closes, d_ms)
                    h4_end = bisect_right(h4_closes, d_ms)
                    if d1_end < WARMUP_V3 or h4_end < WARMUP_V3 or idx < 4:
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
                    ev = evaluate_s02_v2_atr_floor_entry(ms_slice, config=arm_cfg)
                    if ev.passed_core_rules_before_corridor and ev.direction is not None:
                        core_cnt += 1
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
                                    "block_14d": (d_ms - entry_win.start_ms) // (14 * 24 * HOUR),
                                }
                            )
            deb_48 = _debounce_event_dicts(
                elig_events, arm_cfg.max_hold_ms, plan=plan, part_name=part_name
            )
            part_res[part_name] = {
                "core_triggers_before_corridor": core_cnt,
                "eligible_raw": len(elig_events),
                "corridor_pass_rate": (
                    str((D(len(elig_events)) / D(core_cnt)).quantize(D("0.0001")))
                    if core_cnt > 0
                    else "0.0000"
                ),
                "stops_eligible_bps": _summarize_stops(stops_elig),
                "debounced_48h": {k: v for k, v in deb_48.items() if k != "events_kept"},
            }
        inv_by_sym = {
            sym: _verify_candidate_causal_invariance(
                symbol=sym,
                bars_1d=bars_1d_by_sym[sym],
                bars_4h=bars_4h_by_sym[sym],
                bars_1h=bars_1h_by_sym[sym],
                funding=None,
                evaluator=lambda ms, c=arm_cfg: evaluate_s02_v2_atr_floor_entry(ms, config=c),
                primary_frame="1h",
                min_primary_idx=200,
                h4_window=WARMUP_V3,
            )
            for sym in FLOW_TREND_UNIVERSE
        }
        arms_out[arm_cfg.strategy_id] = {
            "strategy_id": arm_cfg.strategy_id,
            "spec_hash": build_s02_v2_atr_floor_sim_spec(arm_cfg).spec_hash,
            "signal_spec_hash": arm_cfg.signal_spec_hash,
            "causal_invariance": {
                "passed": all(v["passed"] for v in inv_by_sym.values()),
                "by_symbol": inv_by_sym,
            },
            "oos_contiguous": part_res["OOS"],
            "dev_reference": part_res["DEV"],
        }

    return {
        "schema_version": S02_ATR_FLOOR_SIM_SCHEMA_VERSION,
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
        "arms": arms_out,
    }


__all__ = [
    "S02_ATR_FLOOR_CONTROL_ID",
    "S02_ATR_FLOOR_EXIT_MODE",
    "S02_ATR_FLOOR_LOCKED_SPEC_SHA256",
    "S02_ATR_FLOOR_SIM_SCHEMA_VERSION",
    "S02_DEFAULT_ENTRY_DELAY_BARS",
    "S02_DEFAULT_TP1_CLOSE_FRACTION",
    "S02_DEFAULT_TP1_R_MULT",
    "S02_DEFAULT_TP2_R_MULT",
    "S02AtrFloorSimulationResult",
    "S02V2AtrFloorSimConfig",
    "S02V2AtrFloorSimulator",
    "SimulatedS02AtrFloorTrade",
    "build_s02_v2_atr_floor_daily_marked_sharpe_summary",
    "build_s02_v2_atr_floor_daily_mtm_series",
    "build_s02_v2_atr_floor_matched_control_config",
    "build_s02_v2_atr_floor_signal_spec",
    "build_s02_v2_atr_floor_sim_spec",
    "evaluate_s02_v2_atr_floor_entry",
    "run_s02_v2_atr_floor_outcome_blind_audit",
    "s02_v2_atr_floor_contiguous_plan",
]
