"""Track N2: Multi-Day Funding Carry + Order-Flow Exhaustion (120h Primary Cap).

Implements ``MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1`` for QUANT v1.5 offline
engineering and outcome-blind pre-cut L1 feasibility (0 trials, 0 real outcome
computation, ``HOLDOUT=LOCKED``):

- Distinct directional-carry mechanism (explicitly NOT arbitrage; ``requires_oi=False``)
  locked to the ``120h`` primary cap (``SWING_MEDIUM``, ``121h`` purge/embargo);
  ``168h`` is strictly deferred and fails closed.
- Causal 4H entry combining excess 24h funding dislocation (30d z-score with
  neutral ``+1.0 bps/8h`` Binance USD-M interest clamp), archived bar-level
  taker order-flow exhaustion (``taker_buy_quote_volume / quote_volume``),
  failed 48h extension, and non-shock Router V3 gating (excludes State F).
- Causal funding-normalization early exit (Sol Amendment ``ALPHA-02``):
  evaluated strictly on finalized ``4h`` closes after ``>= 24h`` elapsed when
  ``(-sign) * r_24h < 0.00005``, and executed at the next eligible modeled
  price (``+5m`` / next 5m open with adverse slippage), never retrospective
  same-close fill.
- Exact 3-way PnL attribution (``carry_r / price_r / friction_r``), carry-haircut
  stress (``0.5x`` favorable / ``1.5x`` adverse funding), carry-only diagnostic,
  and deterministic matched non-crowded control builder (synthetic-tested only).
- Pre-cut L1 data readiness and signal eligibility scanner (zero forward
  returns/PnL, honest pre-cut estimand disclosure per ``ALPHA-01``).

Pure Python stdlib + internal ``quant_core`` / ``quant_research`` imports;
exact ``Decimal`` arithmetic under ``@exact``; zero binary float literals.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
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
    FRAMES,
    FUNDING_GRACE,
    FUNDING_WIDTH,
    HOUR,
    ZERO,
    D,
    ResearchError,
    digest,
    exact,
    timestamp,
)
from .baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from .causal import atr_series, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill, funding_cashflow
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, MarketTape, _decode
from .exp0_admission import canonical_value, domain_digest
from .funding import Cadence
from .interfaces import Decision, EntrySignal, ExitPlan, StrategySpec, TradeIntent
from .multi_horizon_replay import TIER_3_ALL_TAKER_COSTS, scale_cost_model
from .protocol_v2_diagnostics import (
    ClusterObservation,
    assign_time_clusters,
    verify_causal_bar_close_invariance,
)
from .records import Funding, Kline, MarketSlice, validate_symbol
from .simple_baseline import _validate_contiguous_frame
from .simulator import (
    CONSERVATIVE_STOP_FIRST,
    FIXED_INITIAL_RISK,
    FIXED_NOTIONAL,
    NEXT_BAR_OPEN,
    ExecutionCoverage,
    PreparedSignals,
    SimulationConfig,
    SimulationDataGap,
    SimulationResult,
    Simulator,
    Trade,
)
from .validation import Window, guard_research_window, package2_plan, utc_ms

# ---------------------------------------------------------------------------
# Identity, Governance & Locked Mechanism Constants
# ---------------------------------------------------------------------------

N2_SCHEMA_VERSION = "QUANT_RESEARCH_N2_FUNDING_CARRY_EXHAUSTION_V1"
N2_STRATEGY_ID = "MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1"
N2_VERSION = "1"
N2_MECHANISM_CLASS = "DIRECTIONAL_CARRY_NOT_ARBITRAGE"
N2_HORIZON_BUCKET = "SWING_MEDIUM"
N2_PRIMARY_HORIZON_HOURS = 120
N2_PURGE_EMBARGO_HOURS = 121
N2_SIGNAL_FRAME = "4h"

N2_SPEC_DOMAIN = "QUANT/V15/N2/FUNDING_CARRY_SPEC/V1"
N2_REPORT_DOMAIN = "QUANT/V15/N2/L1_FEASIBILITY_REPORT/V1"
_ROUTER_GEN_DOMAIN = "QUANT/V15/N2/ROUTER_GEN/V1"
_ROUTER_PUB_DOMAIN = "QUANT/V15/N2/ROUTER_PUB/V1"
_SOURCE_ORIGIN = "OFFLINE_RESEARCH_SLICE"
_EVIDENCE_LANE = "STAGE2A_HISTORICAL_NO_L2"

WIDTH_5M = FRAMES["5m"]
WIDTH_4H = FRAMES["4h"]
HOLDOUT_START_ISO = "2026-05-01T00:00:00Z"
HOLDOUT_START_MS = utc_ms(HOLDOUT_START_ISO)
WARMUP_START_MS = utc_ms("2023-09-01T00:00:00Z")
DEFAULT_DEV_SQLITE_PATH = Path("/root/.quant-research-data/dev_research.sqlite")
DEFAULT_UNIVERSE: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEV_PARTITION_NAME = "DEV"
WF_PARTITION_NAMES: tuple[str, ...] = ("WF1", "WF2", "WF3", "WF4", "WF5", "WF6")
ALL_PARTITION_NAMES: tuple[str, ...] = (DEV_PARTITION_NAME, *WF_PARTITION_NAMES)

N2_WARMUP_BARS: Mapping[str, int] = MappingProxyType(
    {
        "1d": WARMUP_V3,
        "4h": WARMUP_V3,
        "funding": 90,
    }
)

N2_EXCLUDED_REGIMES: frozenset[RegimeStateV3] = frozenset(
    {
        RegimeStateV3.SHOCK_DISLOCATION,
        RegimeStateV3.INSUFFICIENT_WARMUP,
        RegimeStateV3.UNKNOWN,
    }
)

# Conservative Base Cost: 5 bps taker fee + 1.5 bps slippage per side = 13 bps RT.
N2_BASE_COSTS = CostModel(
    maker_fee=D("0.0005"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("1.5"),
    exit_slippage_bps=D("1.5"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)
N2_TIER3_COSTS = TIER_3_ALL_TAKER_COSTS

# Canonical tick/lot geometry: BTC 0.1/0.001, ETH 0.01/0.001, SOL 0.001/0.1
N2_CANONICAL_INSTRUMENTS: Mapping[str, InstrumentModel] = MappingProxyType(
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

# Pragmatic L1 Pass/Stop Gate Thresholds (evaluated strictly on WF1-WF6 ONLY)
L1_MIN_TAKER_FLOW_COMPLETENESS_PCT = D("99.5")
L1_MIN_WF_OPPORTUNITIES = 15
L1_MIN_WF_FOLDS = 3
L1_MIN_WF_SYMBOLS = 2
L1_MIN_WF_CLUSTERS_120H = 10

L1_VERDICT_PASS = "L1_PASS"
L1_VERDICT_FAIL = "L1_FAIL"

CARRY_NORMALIZATION_EXIT_REASON = "CARRY_NORMALIZATION_EXIT"
MATCHED_CONTROL_FAMILY = "N2_MATCHED_NON_CROWDED_CONTROL_V1"


def _require_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ResearchError(f"{name} must be an exact Decimal (float/bool forbidden)")
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ResearchError(f"{name} must be a finite Decimal")
    return value


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ResearchError(f"{name} must be an int >= {minimum}")
    return value


# ---------------------------------------------------------------------------
# Locked Strategy Specification (120h Primary Cap ONLY; 168h Deferred)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class N2FundingCarrySpec:
    """Immutable locked specification for ``MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1``."""

    strategy_id: str = N2_STRATEGY_ID
    version: str = N2_VERSION
    mechanism_class: str = N2_MECHANISM_CLASS
    is_arbitrage: bool = False
    requires_oi: bool = False
    signal_frame: str = N2_SIGNAL_FRAME
    horizon_bucket: str = N2_HORIZON_BUCKET
    max_hold_hours: int = N2_PRIMARY_HORIZON_HOURS
    purge_embargo_hours: int = N2_PURGE_EMBARGO_HOURS

    # Excess funding dislocation parameters (30d = 90 x 8h settlements)
    funding_neutral_rate: Decimal = D("0.0001")
    funding_short_min_r24h: Decimal = D("0.00025")
    funding_long_max_r24h: Decimal = D("-0.00010")
    funding_r24h_window: int = 3
    funding_z_window: int = 90
    funding_std_floor: Decimal = D("0.00005")
    funding_min_abs_z: Decimal = D("1.50")

    # Taker order-flow exhaustion & failed 48h extension parameters (4h bars)
    tbr_window_bars_4h: int = 6
    failed_ext_bars_4h: int = 12

    # Catastrophe hard stop & causal funding-normalization early exit (ALPHA-02)
    atr_1d_period: int = 14
    catastrophe_stop_atr_1d_mult: Decimal = D("3.0")
    early_exit_min_hold_hours: int = 24
    early_exit_carry_threshold: Decimal = D("0.00005")
    early_exit_delay_bars_5m: int = 1

    # Entry execution band & expiry
    entry_band_bps: Decimal = D("50")
    entry_expiry_hours: int = 4

    # Matched non-crowded control tolerance around neutral clamp (+1.0 bp +/- 0.5 bp)
    control_neutral_tolerance: Decimal = D("0.00005")

    def __post_init__(self) -> None:
        if self.strategy_id != N2_STRATEGY_ID:
            raise ResearchError(f"Unsupported N2 strategy_id: {self.strategy_id!r}")
        if self.mechanism_class != N2_MECHANISM_CLASS or self.is_arbitrage is not False:
            raise ResearchError(
                "Track N2 must be explicitly labeled directional carry (is_arbitrage=False)"
            )
        if self.requires_oi is not False:
            raise ResearchError("Track N2 must remain OI-free (requires_oi=False)")
        if self.signal_frame != "4h":
            raise ResearchError("Track N2 evaluates strictly on finalized 4h closes")
        if type(self.max_hold_hours) is not int or self.max_hold_hours != N2_PRIMARY_HORIZON_HOURS:
            raise ResearchError(
                f"Track N2 primary cap lock: only max_hold_hours={N2_PRIMARY_HORIZON_HOURS} "
                f"is authorized (168h is deferred); got {self.max_hold_hours!r}"
            )
        if self.horizon_bucket != N2_HORIZON_BUCKET:
            raise ResearchError(f"Track N2 horizon_bucket must be {N2_HORIZON_BUCKET!r}")
        _require_int(self.purge_embargo_hours, "purge_embargo_hours", minimum=N2_PURGE_EMBARGO_HOURS)
        _require_int(self.funding_r24h_window, "funding_r24h_window", minimum=1)
        _require_int(self.funding_z_window, "funding_z_window", minimum=self.funding_r24h_window)
        _require_int(self.tbr_window_bars_4h, "tbr_window_bars_4h", minimum=1)
        _require_int(self.failed_ext_bars_4h, "failed_ext_bars_4h", minimum=1)
        _require_int(self.atr_1d_period, "atr_1d_period", minimum=1)
        _require_int(self.early_exit_min_hold_hours, "early_exit_min_hold_hours", minimum=1)
        _require_int(self.early_exit_delay_bars_5m, "early_exit_delay_bars_5m", minimum=1)
        _require_int(self.entry_expiry_hours, "entry_expiry_hours", minimum=1)

        r0 = _require_decimal(self.funding_neutral_rate, "funding_neutral_rate")
        short_min = _require_decimal(self.funding_short_min_r24h, "funding_short_min_r24h")
        long_max = _require_decimal(self.funding_long_max_r24h, "funding_long_max_r24h")
        std_floor = _require_decimal(self.funding_std_floor, "funding_std_floor")
        min_z = _require_decimal(self.funding_min_abs_z, "funding_min_abs_z")
        stop_mult = _require_decimal(
            self.catastrophe_stop_atr_1d_mult, "catastrophe_stop_atr_1d_mult"
        )
        norm_thresh = _require_decimal(
            self.early_exit_carry_threshold, "early_exit_carry_threshold"
        )
        band_bps = _require_decimal(self.entry_band_bps, "entry_band_bps")
        ctrl_tol = _require_decimal(self.control_neutral_tolerance, "control_neutral_tolerance")

        if not (long_max < r0 < short_min):
            raise ResearchError("Require funding_long_max_r24h < funding_neutral_rate < short_min")
        if std_floor <= ZERO or min_z <= ZERO or stop_mult <= ZERO:
            raise ResearchError("std_floor, min_abs_z, and stop multiplier must be positive")
        if norm_thresh < ZERO or ctrl_tol <= ZERO or not (ZERO < band_bps < BPS):
            raise ResearchError("Invalid early-exit threshold, control tolerance, or entry band")

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def early_exit_min_hold_ms(self) -> int:
        return self.early_exit_min_hold_hours * HOUR

    @property
    def spec_sha256(self) -> str:
        return domain_digest(N2_SPEC_DOMAIN, self)

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = canonical_value(self)
        payload["spec_sha256"] = self.spec_sha256
        return payload


DEFAULT_N2_SPEC = N2FundingCarrySpec()


# ---------------------------------------------------------------------------
# Causal Feature Calculations & Router V3 Adapter
# ---------------------------------------------------------------------------


def _build_router_v3_input(market: MarketSlice) -> StrategyEvaluationInput:
    """Build causal Stage-2A Router V3 input (OI-free, no L2 context)."""
    d1_bars = market.bars.get("1d", ())[-WARMUP_V3:]
    h4_bars = market.bars.get("4h", ())[-WARMUP_V3:]
    d1_last = d1_bars[-1].close_ms if d1_bars else 0
    h4_last = h4_bars[-1].close_ms if h4_bars else 0
    generation_id = domain_digest(
        _ROUTER_GEN_DOMAIN,
        {"symbol": market.symbol, "decision_ms": market.decision_ms},
    )
    publication_sha = domain_digest(
        _ROUTER_PUB_DOMAIN,
        {
            "symbol": market.symbol,
            "decision_ms": market.decision_ms,
            "d1_count": len(d1_bars),
            "d1_last_close_ms": d1_last,
            "h4_count": len(h4_bars),
            "h4_last_close_ms": h4_last,
        },
    )
    return StrategyEvaluationInput(
        generation_id=generation_id,
        cycle_ms=market.decision_ms,
        bar_cutoff_ms=market.decision_ms,
        symbol=market.symbol,
        evidence_lane=_EVIDENCE_LANE,
        source_origin=_SOURCE_ORIGIN,
        source_publication_sha256=publication_sha,
        bars={"1d": d1_bars, "4h": h4_bars},
        funding=(),
        oi=(),
        context={},
    )


def _validate_n2_funding(
    market: MarketSlice,
    *,
    min_rows: int,
) -> str | None:
    """Validate funding length and freshness (allowing bounded W1.5B jitter)."""
    rows = market.funding
    if len(rows) < min_rows:
        return "MISSING_FUNDING_HISTORY"
    latest = rows[-1]
    if market.decision_ms - latest.funding_time_ms > FUNDING_WIDTH + FUNDING_GRACE:
        return "STALE_FUNDING_HISTORY"
    return None


@exact
def compute_funding_dislocation(
    funding_rows: Sequence[Funding],
    *,
    spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return ``(r_24h, mu_30d, sd_30d_raw, sd_30d_floored, z_30d)`` causally."""
    if len(funding_rows) < spec.funding_z_window:
        raise ResearchError("Insufficient funding history for 30d z-score")
    window = tuple(row.rate for row in funding_rows[-spec.funding_z_window :])
    recent = window[-spec.funding_r24h_window :]
    r_24h = sum(recent, ZERO) / D(len(recent))
    mu_30d = sum(window, ZERO) / D(len(window))
    variance = sum(((rate - mu_30d) ** 2 for rate in window), ZERO) / D(len(window))
    sd_raw = variance.sqrt()
    sd_floored = max(sd_raw, spec.funding_std_floor)
    z_30d = (r_24h - mu_30d) / sd_floored
    return r_24h, mu_30d, sd_raw, sd_floored, z_30d


@exact
def compute_taker_flow_exhaustion(
    h4_bars: Sequence[Kline],
    *,
    spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
) -> tuple[Decimal, Decimal, Decimal] | None:
    """Compute ``(tbr_24h_now, tbr_24h_prev, delta_tbr)`` or ``None`` if flow data missing."""
    w = spec.tbr_window_bars_4h
    needed = 2 * w
    if len(h4_bars) < needed:
        return None
    recent_slice = h4_bars[-needed:]
    for bar in recent_slice:
        if (
            bar.quote_volume is None
            or bar.taker_buy_quote_volume is None
            or bar.quote_volume <= ZERO
            or bar.taker_buy_quote_volume < ZERO
        ):
            return None
    prev_bars = recent_slice[:w]
    curr_bars = recent_slice[w:]
    prev_qv = sum((b.quote_volume for b in prev_bars), ZERO)
    curr_qv = sum((b.quote_volume for b in curr_bars), ZERO)
    if prev_qv <= ZERO or curr_qv <= ZERO:
        return None
    prev_tbqv = sum((b.taker_buy_quote_volume for b in prev_bars), ZERO)
    curr_tbqv = sum((b.taker_buy_quote_volume for b in curr_bars), ZERO)
    half = D("0.50")
    tbr_prev = prev_tbqv / prev_qv - half
    tbr_now = curr_tbqv / curr_qv - half
    return tbr_now, tbr_prev, tbr_now - tbr_prev


@exact
def _n2_unit_risk(
    *,
    ref_entry: Decimal,
    hard_stop: Decimal,
    sign: int,
    costs: CostModel,
) -> Decimal:
    """Exact stop + all-taker friction unit risk (1.0R = catastrophe stop + RT friction)."""
    entry_est = ref_entry * (D(1) + sign * costs.entry_slippage_bps / BPS)
    stop_est = hard_stop * (D(1) - sign * costs.exit_slippage_bps / BPS)
    fee_est = (
        entry_est * costs.fee_rate(costs.entry_liquidity)
        + stop_est * costs.fee_rate(costs.exit_liquidity)
    )
    return sign * (entry_est - stop_est) + fee_est


@dataclass(frozen=True, slots=True)
class N2FeatureSnapshot:
    """Causal pre-cut feature state at one finalized UTC 4H close."""

    r_24h: Decimal
    mu_30d: Decimal
    sd_30d_raw: Decimal
    sd_30d: Decimal
    z_30d: Decimal
    tbr_24h_now: Decimal | None
    tbr_24h_prev: Decimal | None
    delta_tbr: Decimal | None
    prior_48h_high: Decimal
    prior_48h_low: Decimal
    close_4h: Decimal
    atr_1d: Decimal | None
    regime_state: str
    regime_state_code: str
    funding_candidate_direction: str | None
    flow_exhaustion_ok: bool
    failed_extension_ok: bool


@dataclass(frozen=True, slots=True)
class N2EvaluationDiagnostic:
    """Per-decision causal evaluation record (zero forward outcome fields)."""

    symbol: str
    decision_ms: int
    code: str
    reasons: tuple[str, ...]
    decisions: tuple[Decision, ...]
    spec_sha256: str
    direction: str | None = None
    features: N2FeatureSnapshot | None = None
    regime_snapshot: RegimeSnapshotV3 | None = None
    hard_stop: Decimal | None = None
    risk_per_base: Decimal | None = None


class N2FundingCarryStrategy:
    """Causal ``MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1`` strategy (120h primary cap)."""

    def __init__(
        self,
        *,
        spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        cost_model: CostModel = N2_BASE_COSTS,
    ) -> None:
        if not isinstance(spec, N2FundingCarrySpec):
            raise ResearchError("Expected an N2FundingCarrySpec")
        if not isinstance(instrument, InstrumentModel):
            raise ResearchError("Expected an InstrumentModel")
        if not isinstance(cost_model, CostModel):
            raise ResearchError("Expected a CostModel")

        self.n2_spec = spec
        self.instrument = instrument
        self.cost_model = cost_model
        self.router = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)
        self.spec = StrategySpec(
            strategy_id=spec.strategy_id,
            version=spec.version,
            regime="ROUTER_V3_NON_SHOCK_GATE_V1",
            factors=(
                "FUNDING_EXCESS_30D_ZSCORE_V1",
                "TAKER_BUY_QUOTE_FLOW_EXHAUSTION_24H_V1",
                "FAILED_48H_PRICE_EXTENSION_V1",
                "WILDER_ATR_14_1D_V1",
            ),
            entry="N2_CARRY_FLOW_EXHAUSTION_4H_CLOSE_V1",
            exit="N2_120H_CATASTROPHE_STOP_AND_CAUSAL_CARRY_NORM_V1",
            parameters={
                "schema_version": N2_SCHEMA_VERSION,
                "mechanism_class": spec.mechanism_class,
                "is_arbitrage": False,
                "requires_oi": False,
                "n2_spec": spec,
                "n2_spec_sha256": spec.spec_sha256,
                "cost_model": cost_model,
                "instrument": instrument,
                "warmup_bars": dict(N2_WARMUP_BARS),
            },
            warmup_bars=dict(N2_WARMUP_BARS),
        )

    def reset(self, symbol: str) -> None:
        """Stateless strategy; validates symbol and performs no mutable reset."""
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        """Accept only exact UTC 4-hour close boundaries."""
        return timestamp(decision_ms) % WIDTH_4H == 0

    @exact
    def evaluate_with_diagnostics(self, market: MarketSlice) -> N2EvaluationDiagnostic:
        """Evaluate one strictly causal ``MarketSlice`` on a finalized 4H close."""
        if not isinstance(market, MarketSlice):
            raise ResearchError("Expected a MarketSlice")
        now = market.decision_ms
        spec = self.n2_spec

        if not self.accepts_decision_time(now):
            return N2EvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                code="OFF_CADENCE",
                reasons=("OFF_4H_DECISION_CADENCE",),
                decisions=(),
                spec_sha256=spec.spec_sha256,
            )

        def reject(
            reasons: tuple[str, ...],
            *,
            code: str = "FILTER_REJECTED",
            direction: str | None = None,
            features: N2FeatureSnapshot | None = None,
            snapshot: RegimeSnapshotV3 | None = None,
        ) -> N2EvaluationDiagnostic:
            return N2EvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                code=code,
                reasons=reasons,
                decisions=(Decision(market.symbol, now, code, reasons),),
                spec_sha256=spec.spec_sha256,
                direction=direction,
                features=features,
                regime_snapshot=snapshot,
            )

        # 1. Warmup & contiguity validation (OI never read)
        for frame in ("1d", "4h"):
            if issue := _validate_contiguous_frame(market, frame, N2_WARMUP_BARS[frame]):
                return reject((issue,))
        if issue := _validate_n2_funding(market, min_rows=spec.funding_z_window):
            return reject((issue,))

        # 2. Router V3 non-shock volatility gate (excludes State F, warmup, unknown)
        router_input = _build_router_v3_input(market)
        snapshot = self.router.route(router_input)
        if snapshot.state == RegimeStateV3.SHOCK_DISLOCATION:
            return reject(
                ("EXCLUDED_STATE_F_SHOCK_DISLOCATION", *snapshot.reason_codes),
                snapshot=snapshot,
            )
        if snapshot.state in N2_EXCLUDED_REGIMES:
            return reject(
                (f"EXCLUDED_REGIME:{snapshot.state.value}", *snapshot.reason_codes),
                snapshot=snapshot,
            )

        # 3. Excess funding dislocation (30d rolling z-score)
        r_24h, mu_30d, sd_raw, sd_floored, z_30d = compute_funding_dislocation(
            market.funding, spec=spec
        )
        if r_24h >= spec.funding_short_min_r24h and z_30d >= spec.funding_min_abs_z:
            candidate_dir: str | None = "SHORT"
        elif r_24h <= spec.funding_long_max_r24h and z_30d <= -spec.funding_min_abs_z:
            candidate_dir = "LONG"
        else:
            candidate_dir = None

        # 4. Order-flow exhaustion & failed 48h extension on finalized 4h bars
        h4_bars = market.bars["4h"][-N2_WARMUP_BARS["4h"] :]
        current_4h = h4_bars[-1]
        prior_48h = h4_bars[-(spec.failed_ext_bars_4h + 1) : -1]
        prior_48h_high = max(bar.high for bar in prior_48h)
        prior_48h_low = min(bar.low for bar in prior_48h)

        flow = compute_taker_flow_exhaustion(h4_bars, spec=spec)
        if flow is None:
            feat = N2FeatureSnapshot(
                r_24h=r_24h,
                mu_30d=mu_30d,
                sd_30d_raw=sd_raw,
                sd_30d=sd_floored,
                z_30d=z_30d,
                tbr_24h_now=None,
                tbr_24h_prev=None,
                delta_tbr=None,
                prior_48h_high=prior_48h_high,
                prior_48h_low=prior_48h_low,
                close_4h=current_4h.close,
                atr_1d=None,
                regime_state=snapshot.state.value,
                regime_state_code=snapshot.state_code,
                funding_candidate_direction=candidate_dir,
                flow_exhaustion_ok=False,
                failed_extension_ok=False,
            )
            return reject(
                ("MISSING_TAKER_FLOW_DATA",),
                direction=candidate_dir,
                features=feat,
                snapshot=snapshot,
            )

        tbr_now, tbr_prev, delta_tbr = flow
        if candidate_dir == "SHORT":
            flow_ok = delta_tbr < ZERO
            ext_ok = current_4h.close < prior_48h_high
        elif candidate_dir == "LONG":
            flow_ok = delta_tbr > ZERO
            ext_ok = current_4h.close > prior_48h_low
        else:
            flow_ok = False
            ext_ok = False

        # Compute 1d ATR(14) for catastrophe stop geometry
        d1_bars = market.bars["1d"][-N2_WARMUP_BARS["1d"] :]
        atr_1d = atr_series(d1_bars, spec.atr_1d_period)[-1]

        feat = N2FeatureSnapshot(
            r_24h=r_24h,
            mu_30d=mu_30d,
            sd_30d_raw=sd_raw,
            sd_30d=sd_floored,
            z_30d=z_30d,
            tbr_24h_now=tbr_now,
            tbr_24h_prev=tbr_prev,
            delta_tbr=delta_tbr,
            prior_48h_high=prior_48h_high,
            prior_48h_low=prior_48h_low,
            close_4h=current_4h.close,
            atr_1d=atr_1d,
            regime_state=snapshot.state.value,
            regime_state_code=snapshot.state_code,
            funding_candidate_direction=candidate_dir,
            flow_exhaustion_ok=flow_ok,
            failed_extension_ok=ext_ok,
        )

        if candidate_dir is None:
            return reject(
                ("NO_FUNDING_DISLOCATION",),
                code="NO_SETUP",
                features=feat,
                snapshot=snapshot,
            )
        if not flow_ok:
            return reject(
                ("FLOW_EXHAUSTION_NOT_CONFIRMED",),
                code="NO_SETUP",
                direction=candidate_dir,
                features=feat,
                snapshot=snapshot,
            )
        if not ext_ok:
            return reject(
                ("FAILED_48H_EXTENSION_NOT_CONFIRMED",),
                code="NO_SETUP",
                direction=candidate_dir,
                features=feat,
                snapshot=snapshot,
            )
        if atr_1d <= ZERO:
            return reject(
                ("NON_POSITIVE_ATR_1D",),
                direction=candidate_dir,
                features=feat,
                snapshot=snapshot,
            )

        intent = self._build_trade_intent(
            symbol=market.symbol,
            decision_ms=now,
            direction=candidate_dir,
            regime_label=snapshot.state.value,
            ref_entry=current_4h.close,
            atr_1d=atr_1d,
            family=spec.strategy_id,
        )
        if intent is None:
            return reject(
                ("INVALID_STOP_OR_ENTRY_GEOMETRY",),
                direction=candidate_dir,
                features=feat,
                snapshot=snapshot,
            )

        decision = Decision(
            symbol=market.symbol,
            decision_ms=now,
            code="EXECUTABLE",
            reasons=(
                f"CARRY_{candidate_dir}",
                f"REGIME_{snapshot.state.value}",
                "FLOW_EXHAUSTION_CONFIRMED",
                "FAILED_48H_EXT_CONFIRMED",
            ),
            episode_id=intent.entry.signal_id,
            intent=intent,
        )
        return N2EvaluationDiagnostic(
            symbol=market.symbol,
            decision_ms=now,
            code="EXECUTABLE",
            reasons=decision.reasons,
            decisions=(decision,),
            spec_sha256=spec.spec_sha256,
            direction=candidate_dir,
            features=feat,
            regime_snapshot=snapshot,
            hard_stop=intent.exit.hard_stop,
            risk_per_base=intent.exit.risk_per_base,
        )

    @exact
    def _build_trade_intent(
        self,
        *,
        symbol: str,
        decision_ms: int,
        direction: str,
        regime_label: str,
        ref_entry: Decimal,
        atr_1d: Decimal,
        family: str,
    ) -> TradeIntent | None:
        spec = self.n2_spec
        sign = 1 if direction == "LONG" else -1
        tick = self.instrument.tick
        raw_stop = ref_entry - sign * spec.catastrophe_stop_atr_1d_mult * atr_1d
        hard_stop = round_grid(raw_stop, tick, up=(sign < 0))
        if hard_stop <= ZERO or sign * (ref_entry - hard_stop) <= ZERO:
            return None
        risk_per_base = _n2_unit_risk(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            sign=sign,
            costs=self.cost_model,
        )
        if risk_per_base <= ZERO:
            return None
        entry_low = round_grid(ref_entry * (D(1) - spec.entry_band_bps / BPS), tick, up=False)
        entry_high = round_grid(ref_entry * (D(1) + spec.entry_band_bps / BPS), tick, up=True)
        if entry_low <= ZERO or entry_low > entry_high:
            return None
        signal_id = digest(
            [family, spec.spec_sha256, symbol, decision_ms, direction, hard_stop, risk_per_base]
        )
        entry = EntrySignal(
            signal_id=signal_id,
            symbol=symbol,
            decision_ms=decision_ms,
            direction=direction,
            family=family,
            regime=regime_label,
            entry_low=entry_low,
            entry_high=entry_high,
            expires_ms=decision_ms + spec.entry_expiry_hours * HOUR,
        )
        exit_plan = ExitPlan(
            hard_stop=hard_stop,
            targets=(),
            risk_per_base=risk_per_base,
            max_hold_ms=spec.max_hold_ms,
            trailing=None,
        )
        return TradeIntent(entry=entry, exit=exit_plan, entry_invalidation_price=hard_stop)

    @exact
    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        return self.evaluate_with_diagnostics(market).decisions


# ---------------------------------------------------------------------------
# Causal Replay Executor with ALPHA-02 Funding-Normalization Early Exit
# (Synthetic-Tested Only in L1; NEVER called on real dev_research.sqlite here)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EarlyExitEvent:
    """Audit record proving causal 4H evaluation -> strictly later 5m open fill."""

    symbol: str
    signal_id: str
    direction: str
    signal_close_ms: int
    scheduled_execute_ms: int
    fill_time_ms: int
    observed_r_24h: Decimal
    fill_reference_price: Decimal
    fill_price: Decimal
    outcome: str  # "CARRY_NORMALIZATION_EXIT" or "PREEMPTED_BY_HARD_STOP"


@dataclass(frozen=True, slots=True)
class N2SimulationResult:
    """Replay output wrapping ``SimulationResult`` plus ALPHA-02 early-exit audit log."""

    simulation: SimulationResult
    early_exit_events: tuple[EarlyExitEvent, ...]
    early_exit_enabled: bool
    early_exit_delay_bars: int


@dataclass
class _N2PendingEarlyExit:
    signal_close_ms: int
    scheduled_execute_ms: int
    observed_r_24h: Decimal


@dataclass
class _N2OpenPosition:
    intent: TradeIntent
    opened: Fill
    remaining: Decimal
    exits: list[Fill] = field(default_factory=list)
    funding: list[FundingCashflow] = field(default_factory=list)
    pending_early_exit: _N2PendingEarlyExit | None = None

    def close(self, costs: CostModel, time_ms: int, reference: Decimal, reason: str) -> Fill:
        row = fill(
            costs,
            time_ms=time_ms,
            sign=self.intent.entry.sign,
            quantity=self.remaining,
            reference_price=reference,
            reason=reason,
            target=False,
        )
        self.remaining = ZERO
        self.exits.append(row)
        return row

    def to_trade(self) -> Trade:
        entry = self.intent.entry
        risk = self.opened.quantity * self.intent.exit.risk_per_base
        gross = sum(
            (
                entry.sign * (row.reference_price - self.opened.reference_price) * row.quantity
                for row in self.exits
            ),
            ZERO,
        )
        commission = self.opened.fee + sum((row.fee for row in self.exits), ZERO)
        slip = self.opened.slippage + sum((row.slippage for row in self.exits), ZERO)
        funding_total = sum((row.cashflow for row in self.funding), ZERO)
        net = gross - commission - slip + funding_total
        return Trade(
            intent=self.intent,
            opened=self.opened,
            exits=tuple(self.exits),
            funding=tuple(self.funding),
            initial_risk=risk,
            gross_pnl=gross,
            fees=commission,
            slippage=slip,
            funding_pnl=funding_total,
            net_pnl=net,
            net_r=net / risk,
        )


class _N2FundingClock:
    """Exact funding settlement clock preserving W1.5B Cadence gap checks."""

    def __init__(self, records: Sequence[Funding], start_ms: int, terminal_ms: int, mult: Decimal):
        self.multiplier = mult
        events: list[tuple[int, Funding | None]] = []
        cadence = Cadence()
        for row in records:
            if row.available_ms > terminal_ms:
                break
            previous = cadence.previous_ms
            missing = cadence.observe(row.event_ms, row.interval_hours)
            if missing and previous is not None and cadence.interval_ms is not None:
                for step in range(1, missing + 1):
                    when = previous + step * cadence.interval_ms
                    if start_ms <= when <= terminal_ms:
                        events.append((when, None))
            if start_ms <= row.event_ms <= terminal_ms:
                events.append((row.event_ms, row))
        if cadence.interval_ms and cadence.previous_ms is not None:
            when = cadence.previous_ms + cadence.interval_ms
            if start_ms <= when <= terminal_ms:
                events.append((when, None))
        self._iter = iter(events)
        self._next = next(self._iter, None)

    def advance(
        self,
        time_ms: int,
        position: _N2OpenPosition | None,
        last_close: Decimal | None,
        *,
        include_boundary: bool,
    ) -> None:
        while self._next is not None:
            when, event = self._next
            if when > time_ms or (when == time_ms and not include_boundary):
                return
            if position is not None and position.opened.time_ms < when:
                if event is None:
                    raise SimulationDataGap(
                        f"Missing observed-cadence funding settlement for "
                        f"{position.intent.entry.symbol} at {when}"
                    )
                posted = funding_cashflow(
                    event,
                    sign=position.intent.entry.sign,
                    quantity=position.remaining,
                    last_closed_price=last_close,
                    multiplier=self.multiplier,
                )
                position.funding.append(posted)
            self._next = next(self._iter, None)


class N2FundingCarrySimulator:
    """Offline 5m bar-modeled simulator with ALPHA-02 causal funding-normalization early exit."""

    def __init__(
        self,
        config: SimulationConfig,
        *,
        spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
        censor_window_entries: bool = True,
        early_exit_enabled: bool = True,
        early_exit_delay_bars: int | None = None,
    ) -> None:
        if config.execution_mode != NEXT_BAR_OPEN:
            raise ResearchError("N2FundingCarrySimulator requires NEXT_BAR_OPEN execution mode")
        if config.intrabar_policy != CONSERVATIVE_STOP_FIRST:
            raise ResearchError("N2FundingCarrySimulator requires CONSERVATIVE_STOP_FIRST")
        delay = (
            spec.early_exit_delay_bars_5m
            if early_exit_delay_bars is None
            else early_exit_delay_bars
        )
        _require_int(delay, "early_exit_delay_bars", minimum=1)
        self.config = config
        self.spec = spec
        self.censor_window_entries = bool(censor_window_entries)
        self.early_exit_enabled = bool(early_exit_enabled)
        self.early_exit_delay_bars = delay

    @exact
    def run(
        self,
        tapes: Sequence[MarketTape],
        strategy_factory=None,
        *,
        prepared: PreparedSignals | None = None,
    ) -> N2SimulationResult:
        ordered_tapes = tuple(sorted(tapes, key=lambda t: t.symbol))
        if not ordered_tapes or len({t.symbol for t in ordered_tapes}) != len(ordered_tapes):
            raise ResearchError("Expected nonempty unique symbol tapes")

        base_sim = Simulator(self.config, censor_window_entries=self.censor_window_entries)
        if prepared is None:
            if strategy_factory is None:
                raise ResearchError("Provide either strategy_factory or prepared signals")
            prepared = base_sim.prepare(ordered_tapes, strategy_factory)

        symbols = tuple(t.symbol for t in ordered_tapes)
        if (prepared.start_ms, prepared.end_ms, prepared.symbols) != (
            self.config.start_ms,
            self.config.end_ms,
            symbols,
        ):
            raise ResearchError("Prepared signals do not match simulator window and symbols")

        trades: list[Trade] = []
        early_events: list[EarlyExitEvent] = []
        coverage: list[ExecutionCoverage] = []
        gaps = canceled = suppressed = occupied = censored = 0

        for tape in ordered_tapes:
            intents: dict[int, list[TradeIntent]] = defaultdict(list)
            for decision in prepared.decisions:
                if decision.symbol == tape.symbol and decision.intent is not None:
                    intents[decision.decision_ms].append(decision.intent)
            sym_stats = self._run_symbol(tape, intents, trades, early_events, coverage)
            gaps += sym_stats["gaps"]
            canceled += sym_stats["canceled"]
            suppressed += sym_stats["suppressed"]
            occupied += sym_stats["occupied"]
            censored += sym_stats["censored"]

        sorted_trades = tuple(
            sorted(
                trades,
                key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms),
            )
        )
        sim_result = SimulationResult(
            config=self.config,
            spec_hash=prepared.spec_hash,
            symbols=symbols,
            decisions=prepared.decisions,
            trades=sorted_trades,
            ambiguous_intrabar_count=0,
            data_gap_count=gaps,
            canceled_entry_count=canceled,
            suppressed_entry_count=suppressed,
            execution_coverage=tuple(coverage),
            occupancy_suppression_count=occupied,
            censored_entry_count=censored,
        )
        return N2SimulationResult(
            simulation=sim_result,
            early_exit_events=tuple(early_events),
            early_exit_enabled=self.early_exit_enabled,
            early_exit_delay_bars=self.early_exit_delay_bars,
        )

    def _run_symbol(
        self,
        tape: MarketTape,
        intents: Mapping[int, Sequence[TradeIntent]],
        trades_out: list[Trade],
        early_events_out: list[EarlyExitEvent],
        coverage_out: list[ExecutionCoverage],
    ) -> dict[str, int]:
        config, costs, spec = self.config, self.config.costs, self.spec
        terminal = (config.end_ms - 1) // WIDTH_5M * WIDTH_5M
        funding_clock = _N2FundingClock(
            tape.funding, config.start_ms, terminal, config.funding_multiplier
        )
        funding_avail_ms = tuple(row.available_ms for row in tape.funding)

        position: _N2OpenPosition | None = None
        pending: TradeIntent | None = None
        previous: int | None = None
        last_close: Decimal | None = None

        bars = tape.execution_bars(config.start_ms, config.end_ms)
        first_expected = max(WIDTH_5M, (config.start_ms + WIDTH_5M - 1) // WIDTH_5M * WIDTH_5M)
        expected = max(0, (terminal - first_expected) // WIDTH_5M + 1)
        coverage_out.append(
            ExecutionCoverage(
                symbol=tape.symbol,
                expected_bars=expected,
                observed_bars=len(bars),
                missing_bars=expected - len(bars),
                first_available_ms=bars[0].close_ms if bars else None,
                last_available_ms=bars[-1].close_ms if bars else None,
            )
        )

        stats = {"gaps": 0, "canceled": 0, "suppressed": 0, "occupied": 0, "censored": 0}

        for bar in bars:
            now = bar.close_ms
            if previous is not None and bar.open_ms != previous:
                if position is not None:
                    raise SimulationDataGap(
                        f"Missing 5m execution bar for {tape.symbol} after {previous}"
                    )
                stats["gaps"] += 1
                stats["canceled"] += int(pending is not None)
                pending = None

            # 1. Execute queued entry at NEXT_BAR_OPEN after entry_delay_bars
            if (
                pending is not None
                and bar.open_ms >= pending.entry.decision_ms + config.entry_delay_bars * WIDTH_5M
            ):
                if now != terminal:
                    position = self._book_entry(pending, bar, stats)
                else:
                    stats["canceled"] += 1
                pending = None

            # 2. Gap-through hard stop check at bar.open (CONSERVATIVE_STOP_FIRST)
            if position is not None and position.opened.time_ms < bar.open_ms:
                sign = position.intent.entry.sign
                if sign * (bar.open - position.intent.exit.hard_stop) <= ZERO:
                    closed_fill = position.close(costs, bar.open_ms, bar.open, "HARD_STOP")
                    if position.pending_early_exit is not None:
                        pe = position.pending_early_exit
                        early_events_out.append(
                            EarlyExitEvent(
                                symbol=tape.symbol,
                                signal_id=position.intent.entry.signal_id,
                                direction=position.intent.entry.direction,
                                signal_close_ms=pe.signal_close_ms,
                                scheduled_execute_ms=pe.scheduled_execute_ms,
                                fill_time_ms=closed_fill.time_ms,
                                observed_r_24h=pe.observed_r_24h,
                                fill_reference_price=closed_fill.reference_price,
                                fill_price=closed_fill.price,
                                outcome="PREEMPTED_BY_HARD_STOP",
                            )
                        )
                    trades_out.append(position.to_trade())
                    position = None

            # 3. Execute scheduled ALPHA-02 causal early exit at next eligible 5m open
            if (
                position is not None
                and position.pending_early_exit is not None
                and bar.open_ms >= position.pending_early_exit.scheduled_execute_ms
            ):
                pe = position.pending_early_exit
                if bar.open_ms <= pe.signal_close_ms:
                    raise ResearchError(
                        "ALPHA-02 invariant violation: early exit must occur strictly after 4h close"
                    )
                closed_fill = position.close(
                    costs, bar.open_ms, bar.open, CARRY_NORMALIZATION_EXIT_REASON
                )
                early_events_out.append(
                    EarlyExitEvent(
                        symbol=tape.symbol,
                        signal_id=position.intent.entry.signal_id,
                        direction=position.intent.entry.direction,
                        signal_close_ms=pe.signal_close_ms,
                        scheduled_execute_ms=pe.scheduled_execute_ms,
                        fill_time_ms=closed_fill.time_ms,
                        observed_r_24h=pe.observed_r_24h,
                        fill_reference_price=closed_fill.reference_price,
                        fill_price=closed_fill.price,
                        outcome=CARRY_NORMALIZATION_EXIT_REASON,
                    )
                )
                trades_out.append(position.to_trade())
                position = None

            # 4. Funding settlements strictly prior to bar close
            funding_clock.advance(now, position, last_close, include_boundary=False)
            previous, last_close = now, bar.close

            # 5. Intrabar catastrophe hard stop check
            if position is not None:
                sign = position.intent.entry.sign
                adverse = bar.low if sign == 1 else bar.high
                hard_stop = position.intent.exit.hard_stop
                if sign * adverse <= sign * hard_stop:
                    ref_px = min(bar.open, hard_stop) if sign == 1 else max(bar.open, hard_stop)
                    closed_fill = position.close(costs, now, ref_px, "HARD_STOP")
                    if position.pending_early_exit is not None:
                        pe = position.pending_early_exit
                        early_events_out.append(
                            EarlyExitEvent(
                                symbol=tape.symbol,
                                signal_id=position.intent.entry.signal_id,
                                direction=position.intent.entry.direction,
                                signal_close_ms=pe.signal_close_ms,
                                scheduled_execute_ms=pe.scheduled_execute_ms,
                                fill_time_ms=closed_fill.time_ms,
                                observed_r_24h=pe.observed_r_24h,
                                fill_reference_price=closed_fill.reference_price,
                                fill_price=closed_fill.price,
                                outcome="PREEMPTED_BY_HARD_STOP",
                            )
                        )
                    trades_out.append(position.to_trade())
                    position = None

            # 6. Funding settlements at exact bar close
            funding_clock.advance(now, position, last_close, include_boundary=True)

            # 7. Hard 120h time cap or window end
            if position is not None and (
                now >= position.opened.time_ms + position.intent.exit.max_hold_ms or now == terminal
            ):
                reason = (
                    "TIME_EXIT"
                    if now >= position.opened.time_ms + position.intent.exit.max_hold_ms
                    else "WINDOW_END"
                )
                position.close(costs, now, bar.close, reason)
                trades_out.append(position.to_trade())
                position = None

            # 8. ALPHA-02: Causal funding-normalization evaluation on finalized 4h closes ONLY
            if (
                self.early_exit_enabled
                and position is not None
                and position.pending_early_exit is None
                and now % WIDTH_4H == 0
                and now - position.opened.time_ms >= spec.early_exit_min_hold_ms
            ):
                vis_count = bisect_right(funding_avail_ms, now)
                if vis_count >= spec.funding_r24h_window:
                    recent = tape.funding[vis_count - spec.funding_r24h_window : vis_count]
                    r_24h = sum((r.rate for r in recent), ZERO) / D(len(recent))
                    carry_remaining = -position.intent.entry.sign * r_24h
                    if carry_remaining < spec.early_exit_carry_threshold:
                        # Never close retrospectively at bar.close (now).
                        # Execute at next eligible 5m open (+early_exit_delay_bars * 5m).
                        position.pending_early_exit = _N2PendingEarlyExit(
                            signal_close_ms=now,
                            scheduled_execute_ms=now + self.early_exit_delay_bars * WIDTH_5M,
                            observed_r_24h=r_24h,
                        )

            # 9. Invalidate/expire any pending entry before queuing new intents
            if pending is not None:
                sign = pending.entry.sign
                adverse = bar.low if sign == 1 else bar.high
                inval = pending.entry_invalidation_price or pending.exit.hard_stop
                if sign * adverse <= max(sign * inval, sign * pending.exit.hard_stop) or (
                    now >= pending.entry.expires_ms
                ):
                    stats["canceled"] += 1
                    pending = None

            for intent in intents.get(now, ()):
                if position is None and pending is None and now < terminal:
                    pending = intent
                else:
                    stats["suppressed"] += 1
                    stats["occupied"] += int(position is not None or pending is not None)

        if position is not None:
            raise SimulationDataGap(
                f"Missing terminal execution bar for {tape.symbol} at {terminal}"
            )
        stats["canceled"] += int(pending is not None)
        return stats

    def _book_entry(
        self, intent: TradeIntent, bar: Kline, stats: dict[str, int]
    ) -> _N2OpenPosition | None:
        config = self.config
        fill_ms = bar.open_ms
        if self.censor_window_entries and fill_ms + intent.exit.max_hold_ms >= config.end_ms:
            stats["censored"] += 1
            return None
        entry, plan = intent.entry, intent.exit
        if fill_ms >= entry.expires_ms:
            stats["canceled"] += 1
            return None
        reference = bar.open
        price = reference * (D(1) + entry.sign * config.costs.entry_slippage_bps / BPS)
        invalidation = intent.entry_invalidation_price or plan.hard_stop
        if (
            not entry.entry_low <= price <= entry.entry_high
            or entry.sign * price <= entry.sign * plan.hard_stop
            or entry.sign * reference <= max(entry.sign * plan.hard_stop, entry.sign * invalidation)
        ):
            stats["canceled"] += 1
            return None
        quantity = config.quantity
        if config.sizing_mode == FIXED_INITIAL_RISK:
            quantity = config.target_risk_usdt / plan.risk_per_base
        elif config.sizing_mode == FIXED_NOTIONAL:
            quantity = config.target_notional_usdt / price
        booked = fill(
            config.costs,
            time_ms=fill_ms,
            sign=entry.sign,
            quantity=quantity,
            reference_price=reference,
            reason="ENTRY",
            entry=True,
        )
        return _N2OpenPosition(intent=intent, opened=booked, remaining=quantity)


# ---------------------------------------------------------------------------
# Exact 3-Way PnL Attribution, Carry-Haircut Stress & Carry-Only Diagnostic
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TradePnLAttribution:
    """Exact 3-way decomposition: ``net_r == price_r + carry_r + friction_r``."""

    symbol: str
    signal_id: str
    direction: str
    opened_ms: int
    closed_ms: int
    exit_reason: str
    initial_risk_usdt: Decimal
    price_pnl_usdt: Decimal
    carry_pnl_usdt: Decimal
    friction_pnl_usdt: Decimal
    net_pnl_usdt: Decimal
    price_r: Decimal
    carry_r: Decimal
    friction_r: Decimal
    net_r: Decimal
    funding_settlement_count: int
    favorable_funding_usdt: Decimal
    adverse_funding_usdt: Decimal
    proxy_mark_settlements: int


@dataclass(frozen=True, slots=True)
class AggregatePnLAttribution:
    """Portfolio-level 3-way PnL attribution across trades."""

    trade_count: int
    total_price_r: Decimal
    total_carry_r: Decimal
    total_friction_r: Decimal
    total_net_r: Decimal
    mean_price_r: Decimal | None
    mean_carry_r: Decimal | None
    mean_friction_r: Decimal | None
    mean_net_r: Decimal | None
    total_price_pnl_usdt: Decimal
    total_carry_pnl_usdt: Decimal
    total_friction_pnl_usdt: Decimal
    total_net_pnl_usdt: Decimal
    total_favorable_funding_usdt: Decimal
    total_adverse_funding_usdt: Decimal
    total_funding_settlements: int
    proxy_mark_settlements: int
    per_trade: tuple[TradePnLAttribution, ...]


@exact
def compute_trade_attribution(trade: Trade) -> TradePnLAttribution:
    """Decompose one ``Trade`` into exact ``price_r``, ``carry_r``, and ``friction_r``."""
    risk = trade.initial_risk
    if risk <= ZERO:
        raise ResearchError("Trade initial_risk must be positive")
    price_usdt = trade.gross_pnl
    carry_usdt = trade.funding_pnl
    friction_usdt = -(trade.fees + trade.slippage)
    net_usdt = price_usdt + carry_usdt + friction_usdt
    if abs(net_usdt - trade.net_pnl) > D("1e-30"):
        raise ResearchError("3-way USDT PnL identity violated")
    fav_usdt = sum((cf.cashflow for cf in trade.funding if cf.cashflow > ZERO), ZERO)
    adv_usdt = sum((cf.cashflow for cf in trade.funding if cf.cashflow < ZERO), ZERO)
    proxy_count = sum(1 for cf in trade.funding if cf.mark_basis != "ARCHIVED_MARK")
    return TradePnLAttribution(
        symbol=trade.intent.entry.symbol,
        signal_id=trade.intent.entry.signal_id,
        direction=trade.intent.entry.direction,
        opened_ms=trade.opened.time_ms,
        closed_ms=trade.closed_ms,
        exit_reason=trade.exits[-1].reason,
        initial_risk_usdt=risk,
        price_pnl_usdt=price_usdt,
        carry_pnl_usdt=carry_usdt,
        friction_pnl_usdt=friction_usdt,
        net_pnl_usdt=net_usdt,
        price_r=price_usdt / risk,
        carry_r=carry_usdt / risk,
        friction_r=friction_usdt / risk,
        net_r=net_usdt / risk,
        funding_settlement_count=len(trade.funding),
        favorable_funding_usdt=fav_usdt,
        adverse_funding_usdt=adv_usdt,
        proxy_mark_settlements=proxy_count,
    )


@exact
def compute_aggregate_attribution(trades: Sequence[Trade]) -> AggregatePnLAttribution:
    """Aggregate exact 3-way ``price_r / carry_r / friction_r`` across trades."""
    rows = tuple(compute_trade_attribution(t) for t in trades)
    n = len(rows)
    tot_price_r = sum((r.price_r for r in rows), ZERO)
    tot_carry_r = sum((r.carry_r for r in rows), ZERO)
    tot_fric_r = sum((r.friction_r for r in rows), ZERO)
    tot_net_r = sum((r.net_r for r in rows), ZERO)
    return AggregatePnLAttribution(
        trade_count=n,
        total_price_r=tot_price_r,
        total_carry_r=tot_carry_r,
        total_friction_r=tot_fric_r,
        total_net_r=tot_net_r,
        mean_price_r=(tot_price_r / D(n)) if n else None,
        mean_carry_r=(tot_carry_r / D(n)) if n else None,
        mean_friction_r=(tot_fric_r / D(n)) if n else None,
        mean_net_r=(tot_net_r / D(n)) if n else None,
        total_price_pnl_usdt=sum((r.price_pnl_usdt for r in rows), ZERO),
        total_carry_pnl_usdt=sum((r.carry_pnl_usdt for r in rows), ZERO),
        total_friction_pnl_usdt=sum((r.friction_pnl_usdt for r in rows), ZERO),
        total_net_pnl_usdt=sum((r.net_pnl_usdt for r in rows), ZERO),
        total_favorable_funding_usdt=sum((r.favorable_funding_usdt for r in rows), ZERO),
        total_adverse_funding_usdt=sum((r.adverse_funding_usdt for r in rows), ZERO),
        total_funding_settlements=sum(r.funding_settlement_count for r in rows),
        proxy_mark_settlements=sum(r.proxy_mark_settlements for r in rows),
        per_trade=rows,
    )


@dataclass(frozen=True, slots=True)
class CarryHaircutTradeResult:
    """Fixed-episode trade repriced under asymmetric carry haircut & friction stress."""

    symbol: str
    signal_id: str
    base_net_r: Decimal
    stressed_price_r: Decimal
    stressed_carry_r: Decimal
    stressed_friction_r: Decimal
    stressed_net_r: Decimal
    stressed_carry_usdt: Decimal
    stressed_friction_usdt: Decimal


@dataclass(frozen=True, slots=True)
class CarryHaircutStressReport:
    """Portfolio carry-haircut stress summary (default ``0.5x`` fav / ``1.5x`` adv)."""

    label: str
    favorable_funding_mult: Decimal
    adverse_funding_mult: Decimal
    friction_multiplier: Decimal
    trade_count: int
    base_mean_net_r: Decimal | None
    stressed_mean_price_r: Decimal | None
    stressed_mean_carry_r: Decimal | None
    stressed_mean_friction_r: Decimal | None
    stressed_mean_net_r: Decimal | None
    stressed_total_net_r: Decimal
    per_trade: tuple[CarryHaircutTradeResult, ...]


@exact
def apply_carry_haircut_stress(
    trades: Sequence[Trade],
    *,
    base_costs: CostModel = N2_BASE_COSTS,
    favorable_funding_mult: Decimal = D("0.5"),
    adverse_funding_mult: Decimal = D("1.5"),
    friction_multiplier: Decimal = D("1.0"),
    override_costs: CostModel | None = None,
    label: str = "carry_haircut_0.5x_fav_1.5x_adv",
) -> CarryHaircutStressReport:
    """Reprice fixed-episode trades with asymmetric funding haircut and optional friction stress."""
    fav_m = _require_decimal(favorable_funding_mult, "favorable_funding_mult")
    adv_m = _require_decimal(adverse_funding_mult, "adverse_funding_mult")
    fric_m = _require_decimal(friction_multiplier, "friction_multiplier")
    if fav_m < ZERO or adv_m < ZERO or fric_m <= ZERO:
        raise ResearchError("Stress multipliers must be nonnegative (friction > 0)")

    stressed_costs = (
        override_costs if override_costs is not None else scale_cost_model(base_costs, fric_m)
    )
    results: list[CarryHaircutTradeResult] = []
    for trade in trades:
        sign = trade.intent.entry.sign
        risk = trade.initial_risk
        entry_fill = fill(
            stressed_costs,
            time_ms=trade.opened.time_ms,
            sign=sign,
            quantity=trade.opened.quantity,
            reference_price=trade.opened.reference_price,
            reason=trade.opened.reason,
            entry=True,
        )
        exit_fills = tuple(
            fill(
                stressed_costs,
                time_ms=ex.time_ms,
                sign=sign,
                quantity=ex.quantity,
                reference_price=ex.reference_price,
                reason=ex.reason,
                target=False,
            )
            for ex in trade.exits
        )
        stressed_fees = entry_fill.fee + sum((ex.fee for ex in exit_fills), ZERO)
        stressed_slip = entry_fill.slippage + sum((ex.slippage for ex in exit_fills), ZERO)
        stressed_fric_usdt = -(stressed_fees + stressed_slip)

        stressed_carry_usdt = ZERO
        for cf in trade.funding:
            if cf.cashflow > ZERO:
                stressed_carry_usdt += cf.cashflow * fav_m
            elif cf.cashflow < ZERO:
                stressed_carry_usdt += cf.cashflow * adv_m

        stressed_net_usdt = trade.gross_pnl + stressed_carry_usdt + stressed_fric_usdt
        results.append(
            CarryHaircutTradeResult(
                symbol=trade.intent.entry.symbol,
                signal_id=trade.intent.entry.signal_id,
                base_net_r=trade.net_r,
                stressed_price_r=trade.gross_pnl / risk,
                stressed_carry_r=stressed_carry_usdt / risk,
                stressed_friction_r=stressed_fric_usdt / risk,
                stressed_net_r=stressed_net_usdt / risk,
                stressed_carry_usdt=stressed_carry_usdt,
                stressed_friction_usdt=stressed_fric_usdt,
            )
        )

    n = len(results)
    tot_net_r = sum((r.stressed_net_r for r in results), ZERO)
    return CarryHaircutStressReport(
        label=label,
        favorable_funding_mult=fav_m,
        adverse_funding_mult=adv_m,
        friction_multiplier=fric_m,
        trade_count=n,
        base_mean_net_r=(sum((r.base_net_r for r in results), ZERO) / D(n)) if n else None,
        stressed_mean_price_r=(
            sum((r.stressed_price_r for r in results), ZERO) / D(n) if n else None
        ),
        stressed_mean_carry_r=(
            sum((r.stressed_carry_r for r in results), ZERO) / D(n) if n else None
        ),
        stressed_mean_friction_r=(
            sum((r.stressed_friction_r for r in results), ZERO) / D(n) if n else None
        ),
        stressed_mean_net_r=(tot_net_r / D(n)) if n else None,
        stressed_total_net_r=tot_net_r,
        per_trade=tuple(results),
    )


@dataclass(frozen=True, slots=True)
class CarryOnlyDiagnostic:
    """Separates contractual carry coverage of friction from ex-funding price alpha."""

    trade_count: int
    carry_gross_mean_r: Decimal | None
    friction_mean_r: Decimal | None
    carry_only_net_mean_r: Decimal | None
    haircut_carry_gross_mean_r: Decimal | None
    haircut_carry_only_net_mean_r: Decimal | None
    price_only_gross_mean_r: Decimal | None
    price_only_net_mean_r: Decimal | None
    carry_to_friction_coverage_ratio: Decimal | None


@exact
def compute_carry_only_diagnostic(
    trades: Sequence[Trade],
    *,
    base_costs: CostModel = N2_BASE_COSTS,
    favorable_funding_mult: Decimal = D("0.5"),
    adverse_funding_mult: Decimal = D("1.5"),
) -> CarryOnlyDiagnostic:
    """Compute carry-only net-of-friction and price-only ex-funding diagnostics."""
    attr = compute_aggregate_attribution(trades)
    if attr.trade_count == 0:
        return CarryOnlyDiagnostic(
            trade_count=0,
            carry_gross_mean_r=None,
            friction_mean_r=None,
            carry_only_net_mean_r=None,
            haircut_carry_gross_mean_r=None,
            haircut_carry_only_net_mean_r=None,
            price_only_gross_mean_r=None,
            price_only_net_mean_r=None,
            carry_to_friction_coverage_ratio=None,
        )
    haircut = apply_carry_haircut_stress(
        trades,
        base_costs=base_costs,
        favorable_funding_mult=favorable_funding_mult,
        adverse_funding_mult=adverse_funding_mult,
        friction_multiplier=D("1.0"),
    )
    assert attr.mean_carry_r is not None and attr.mean_friction_r is not None
    assert attr.mean_price_r is not None and haircut.stressed_mean_carry_r is not None
    friction_cost_abs = -attr.total_friction_pnl_usdt
    coverage_ratio = (
        attr.total_carry_pnl_usdt / friction_cost_abs if friction_cost_abs > ZERO else None
    )
    return CarryOnlyDiagnostic(
        trade_count=attr.trade_count,
        carry_gross_mean_r=attr.mean_carry_r,
        friction_mean_r=attr.mean_friction_r,
        carry_only_net_mean_r=attr.mean_carry_r + attr.mean_friction_r,
        haircut_carry_gross_mean_r=haircut.stressed_mean_carry_r,
        haircut_carry_only_net_mean_r=haircut.stressed_mean_carry_r + attr.mean_friction_r,
        price_only_gross_mean_r=attr.mean_price_r,
        price_only_net_mean_r=attr.mean_price_r + attr.mean_friction_r,
        carry_to_friction_coverage_ratio=coverage_ratio,
    )


# ---------------------------------------------------------------------------
# Deterministic Matched Non-Crowded Control Builder (Two-Factor Isolation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MatchedControlPair:
    """1-to-1 causal pairing of an N2 treatment signal to a prior non-crowded control."""

    symbol: str
    direction: str
    treatment_signal_id: str
    treatment_decision_ms: int
    control_signal_id: str
    control_decision_ms: int
    control_r_24h: Decimal
    control_intent: TradeIntent


@dataclass(frozen=True, slots=True)
class MatchedControlBuildResult:
    """Deterministic matched non-crowded control schedule + unmatched audit."""

    pairs: tuple[MatchedControlPair, ...]
    unmatched_treatment_ids: tuple[str, ...]
    control_decisions: tuple[Decision, ...]


@exact
def build_matched_non_crowded_controls(
    treatment_intents: Sequence[TradeIntent],
    tapes: Mapping[str, MarketTape],
    *,
    window_start_ms: int,
    window_end_ms: int,
    spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
    instruments: Mapping[str, InstrumentModel] = N2_CANONICAL_INSTRUMENTS,
    cost_model: CostModel = N2_BASE_COSTS,
) -> MatchedControlBuildResult:
    """Build causal 1-to-1 matched non-crowded controls (nearest prior 4H <= t - 120h).

    Controls satisfy ``|r_24h - 0.0001| < 0.00005``, non-shock Router V3, same symbol
    and direction, identical ``3.0 * ATR_14(1d)`` stop and ``120h`` hold cap, and
    strict non-overlap (``>= 120h``) with both the treatment and other controls.
    """
    timestamp(window_start_ms)
    timestamp(window_end_ms)
    if window_end_ms <= window_start_ms:
        raise ResearchError("Empty matching window")

    ordered = sorted(
        treatment_intents,
        key=lambda item: (item.entry.decision_ms, item.entry.symbol, item.entry.signal_id),
    )
    router = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)
    used_control_times: dict[str, list[int]] = defaultdict(list)
    pairs: list[MatchedControlPair] = []
    unmatched: list[str] = []
    control_decisions: list[Decision] = []

    for treat in ordered:
        sym = treat.entry.symbol
        t_treat = treat.entry.decision_ms
        direction = treat.entry.direction
        tape = tapes.get(sym)
        if tape is None:
            unmatched.append(treat.entry.signal_id)
            continue

        instrument = instruments.get(sym, DEFAULT_INSTRUMENT)
        helper_strat = N2FundingCarryStrategy(
            spec=spec, instrument=instrument, cost_model=cost_model
        )
        max_ctrl_ms = t_treat - spec.max_hold_ms
        if max_ctrl_ms < window_start_ms:
            unmatched.append(treat.entry.signal_id)
            continue

        # Collect candidate finalized 4h closes in [window_start_ms, max_ctrl_ms]
        h4_all = tape.bars.get("4h", ())
        candidates = [
            bar.close_ms
            for bar in h4_all
            if window_start_ms <= bar.close_ms <= max_ctrl_ms and bar.close_ms % WIDTH_4H == 0
        ]

        matched_pair: MatchedControlPair | None = None
        # Search nearest strictly prior bar first (descending order)
        for t_ctrl in reversed(candidates):
            if any(abs(t_ctrl - prev) < spec.max_hold_ms for prev in used_control_times[sym]):
                continue
            try:
                market = tape.slice(t_ctrl, warmup_bars=dict(N2_WARMUP_BARS))
            except ResearchError:
                continue
            if _validate_contiguous_frame(market, "1d", N2_WARMUP_BARS["1d"]) is not None:
                continue
            if _validate_contiguous_frame(market, "4h", N2_WARMUP_BARS["4h"]) is not None:
                continue
            if _validate_n2_funding(market, min_rows=spec.funding_r24h_window) is not None:
                continue

            recent_f = market.funding[-spec.funding_r24h_window :]
            r_24h = sum((row.rate for row in recent_f), ZERO) / D(len(recent_f))
            if abs(r_24h - spec.funding_neutral_rate) >= spec.control_neutral_tolerance:
                continue

            snapshot = router.route(_build_router_v3_input(market))
            if snapshot.state in N2_EXCLUDED_REGIMES:
                continue

            d1_bars = market.bars["1d"][-N2_WARMUP_BARS["1d"] :]
            atr_1d = atr_series(d1_bars, spec.atr_1d_period)[-1]
            if atr_1d <= ZERO:
                continue

            ref_entry = market.bars["4h"][-1].close
            ctrl_intent = helper_strat._build_trade_intent(
                symbol=sym,
                decision_ms=t_ctrl,
                direction=direction,
                regime_label=snapshot.state.value,
                ref_entry=ref_entry,
                atr_1d=atr_1d,
                family=MATCHED_CONTROL_FAMILY,
            )
            if ctrl_intent is None:
                continue

            used_control_times[sym].append(t_ctrl)
            matched_pair = MatchedControlPair(
                symbol=sym,
                direction=direction,
                treatment_signal_id=treat.entry.signal_id,
                treatment_decision_ms=t_treat,
                control_signal_id=ctrl_intent.entry.signal_id,
                control_decision_ms=t_ctrl,
                control_r_24h=r_24h,
                control_intent=ctrl_intent,
            )
            pairs.append(matched_pair)
            control_decisions.append(
                Decision(
                    symbol=sym,
                    decision_ms=t_ctrl,
                    code="EXECUTABLE",
                    reasons=(
                        MATCHED_CONTROL_FAMILY,
                        f"MATCHED_TO_{treat.entry.signal_id[:12]}",
                    ),
                    episode_id=ctrl_intent.entry.signal_id,
                    intent=ctrl_intent,
                )
            )
            break

        if matched_pair is None:
            unmatched.append(treat.entry.signal_id)

    sorted_decisions = tuple(
        sorted(control_decisions, key=lambda d: (d.decision_ms, d.symbol, d.episode_id or ""))
    )
    return MatchedControlBuildResult(
        pairs=tuple(pairs),
        unmatched_treatment_ids=tuple(unmatched),
        control_decisions=sorted_decisions,
    )


@dataclass(frozen=True, slots=True)
class TreatmentControlComparison:
    """Paired two-factor isolation: total net R increment vs price-only increment."""

    paired_trade_count: int
    treatment_mean_net_r: Decimal | None
    control_mean_net_r: Decimal | None
    total_net_r_increment: Decimal | None
    treatment_mean_price_r: Decimal | None
    control_mean_price_r: Decimal | None
    price_only_gross_increment_r: Decimal | None
    treatment_mean_price_net_r: Decimal | None
    control_mean_price_net_r: Decimal | None
    price_only_ex_funding_increment_r: Decimal | None
    carry_r_increment: Decimal | None


@exact
def compare_treatment_vs_control(
    treatment_trades: Sequence[Trade],
    control_trades: Sequence[Trade],
    pairs: Sequence[MatchedControlPair],
) -> TreatmentControlComparison:
    """Compare matched treatment vs non-crowded control trades on total & price-only R."""
    treat_by_id = {t.intent.entry.signal_id: compute_trade_attribution(t) for t in treatment_trades}
    ctrl_by_id = {t.intent.entry.signal_id: compute_trade_attribution(t) for t in control_trades}

    matched: list[tuple[TradePnLAttribution, TradePnLAttribution]] = []
    for pair in pairs:
        ta = treat_by_id.get(pair.treatment_signal_id)
        ca = ctrl_by_id.get(pair.control_signal_id)
        if ta is not None and ca is not None:
            matched.append((ta, ca))

    n = len(matched)
    if n == 0:
        return TreatmentControlComparison(
            paired_trade_count=0,
            treatment_mean_net_r=None,
            control_mean_net_r=None,
            total_net_r_increment=None,
            treatment_mean_price_r=None,
            control_mean_price_r=None,
            price_only_gross_increment_r=None,
            treatment_mean_price_net_r=None,
            control_mean_price_net_r=None,
            price_only_ex_funding_increment_r=None,
            carry_r_increment=None,
        )

    dn = D(n)
    t_net = sum((ta.net_r for ta, _ in matched), ZERO) / dn
    c_net = sum((ca.net_r for _, ca in matched), ZERO) / dn
    t_price = sum((ta.price_r for ta, _ in matched), ZERO) / dn
    c_price = sum((ca.price_r for _, ca in matched), ZERO) / dn
    t_price_net = sum((ta.price_r + ta.friction_r for ta, _ in matched), ZERO) / dn
    c_price_net = sum((ca.price_r + ca.friction_r for _, ca in matched), ZERO) / dn
    t_carry = sum((ta.carry_r for ta, _ in matched), ZERO) / dn
    c_carry = sum((ca.carry_r for _, ca in matched), ZERO) / dn

    return TreatmentControlComparison(
        paired_trade_count=n,
        treatment_mean_net_r=t_net,
        control_mean_net_r=c_net,
        total_net_r_increment=t_net - c_net,
        treatment_mean_price_r=t_price,
        control_mean_price_r=c_price,
        price_only_gross_increment_r=t_price - c_price,
        treatment_mean_price_net_r=t_price_net,
        control_mean_price_net_r=c_price_net,
        price_only_ex_funding_increment_r=t_price_net - c_price_net,
        carry_r_increment=t_carry - c_carry,
    )


# ---------------------------------------------------------------------------
# Pre-Cut L1 Data Readiness & Pragmatic Feasibility Scan (0 Trials, 0 Outcomes)
# ---------------------------------------------------------------------------


def n2_canonical_partition_windows(
    *,
    purge_embargo_hours: int = N2_PURGE_EMBARGO_HOURS,
) -> Mapping[str, Window]:
    """Return Package-2 DEV and WF1-WF6 effective windows with symmetric 121h purge/embargo."""
    _require_int(purge_embargo_hours, "purge_embargo_hours", minimum=N2_PURGE_EMBARGO_HOURS)
    pad_ms = purge_embargo_hours * HOUR
    cal_windows = package2_plan().config.calendar_windows
    mapping: dict[str, Window] = {}
    for idx, name in enumerate(ALL_PARTITION_NAMES):
        raw = cal_windows[idx]
        eff = Window(raw.start_ms + pad_ms, raw.end_ms - pad_ms)
        guard_research_window(eff.start_ms, eff.end_ms)
        if eff.end_ms > HOLDOUT_START_MS:
            raise ResearchError(f"Partition {name} exceeds holdout boundary {HOLDOUT_START_ISO}")
        mapping[name] = eff
    return MappingProxyType(mapping)


def _assert_dev_only_sqlite(db_path: str | Path) -> Path:
    """Verify read-only DEV_ONLY SQLite path (reject holdout filename or SEALED_APP_ID)."""
    resolved = Path(db_path).expanduser().resolve()
    if "holdout" in resolved.name.casefold():
        raise ResearchError(f"HOLDOUT_LOCKED: forbidden holdout filename: {resolved}")
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"DEV_ONLY SQLite file not found: {resolved}")
    with resolved.open("rb") as fh:
        header = fh.read(72)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ResearchError(f"Not a SQLite 3 database: {resolved}")
    app_id = int.from_bytes(header[68:72], "big")
    if app_id == SEALED_APP_ID:
        raise ResearchError(f"HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT app_id rejected: {resolved}")
    if app_id != APP_ID:
        raise ResearchError(f"Unexpected SQLite application_id={hex(app_id)}")
    return resolved


@dataclass(frozen=True, slots=True)
class PreCutOpportunityRecord:
    """Strictly pre-cut eligible signal metadata (zero forward price or outcome fields)."""

    partition: str
    symbol: str
    decision_ms: int
    direction: str
    regime_state: str
    r_24h: Decimal
    z_30d: Decimal
    delta_tbr: Decimal
    signal_id: str


def _debounce_per_symbol_120h(
    records: Sequence[PreCutOpportunityRecord],
    *,
    horizon_ms: int = N2_PRIMARY_HORIZON_HOURS * HOUR,
) -> tuple[PreCutOpportunityRecord, ...]:
    """Conservative non-overlapping per-symbol opportunity count under 120h worst-case hold."""
    ordered = sorted(records, key=lambda r: (r.symbol, r.decision_ms, r.signal_id))
    kept: list[PreCutOpportunityRecord] = []
    last_by_sym: dict[str, int] = {}
    for rec in ordered:
        prev = last_by_sym.get(rec.symbol)
        if prev is None or rec.decision_ms - prev >= horizon_ms:
            kept.append(rec)
            last_by_sym[rec.symbol] = rec.decision_ms
    return tuple(sorted(kept, key=lambda r: (r.decision_ms, r.symbol, r.signal_id)))


def _count_120h_clusters(records: Sequence[PreCutOpportunityRecord]) -> int:
    """Count independent 120h CONNECTED_GAP clusters across symbols (outcome-blind)."""
    if not records:
        return 0
    obs = tuple(
        ClusterObservation(
            observation_id=f"{r.partition}:{r.symbol}:{r.decision_ms}",
            cluster_id="UNASSIGNED",
            timestamp_ms=r.decision_ms,
            net_r=ZERO,
            symbol=r.symbol,
        )
        for r in records
    )
    clustered = assign_time_clusters(
        obs,
        cluster_window_ms=N2_PRIMARY_HORIZON_HOURS * HOUR,
        mode="CONNECTED_GAP",
    )
    return len({row.cluster_id for row in clustered})


def _audit_klines_flow_readiness(
    conn: sqlite3.Connection,
    *,
    symbols: Sequence[str],
    windows: Mapping[str, Window],
) -> dict[str, Any]:
    """Audit ``taker_buy_quote_volume`` & ``quote_volume > 0`` completeness & 4h cadence."""
    per_partition_4h: dict[str, Any] = {}
    overall_4h_total = 0
    overall_4h_non_null_tbqv = 0
    overall_4h_valid_flow = 0
    overall_4h_cadence_gaps = 0
    overall_all_frames_total = 0
    overall_all_frames_valid = 0

    for part_name, win in windows.items():
        part_total = 0
        part_non_null = 0
        part_valid = 0
        part_gaps = 0
        by_sym: dict[str, Any] = {}

        for sym in symbols:
            row_4h = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    SUM(CASE WHEN taker_buy_quote_volume IS NOT NULL THEN 1 ELSE 0 END) AS non_null_tbqv,
                    SUM(CASE WHEN taker_buy_quote_volume IS NOT NULL
                             AND quote_volume IS NOT NULL
                             AND CAST(quote_volume AS REAL) > 0
                             AND CAST(taker_buy_quote_volume AS REAL) >= 0
                        THEN 1 ELSE 0 END) AS valid_flow_rows,
                    MIN(available_ms) AS first_ms,
                    MAX(available_ms) AS last_ms
                FROM klines
                WHERE symbol=? AND frame='4h' AND available_ms>=? AND available_ms<?
                """,
                (sym, win.start_ms, win.end_ms),
            ).fetchone()
            tot = int(row_4h["total_rows"] or 0)
            nn = int(row_4h["non_null_tbqv"] or 0)
            vf = int(row_4h["valid_flow_rows"] or 0)

            # Check exact 4h cadence continuity via available_ms spacing
            ts_rows = conn.execute(
                "SELECT available_ms FROM klines WHERE symbol=? AND frame='4h' "
                "AND available_ms>=? AND available_ms<? ORDER BY available_ms",
                (sym, win.start_ms, win.end_ms),
            ).fetchall()
            cadence_gaps = 0
            prev_ms: int | None = None
            for tr in ts_rows:
                cur_ms = int(tr["available_ms"])
                if prev_ms is not None and cur_ms - prev_ms != WIDTH_4H:
                    cadence_gaps += 1
                prev_ms = cur_ms

            # Also check all archived frames (1d, 4h, 1h, 15m, 5m) completeness
            row_all = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    SUM(CASE WHEN taker_buy_quote_volume IS NOT NULL
                             AND quote_volume IS NOT NULL
                             AND CAST(quote_volume AS REAL) > 0
                        THEN 1 ELSE 0 END) AS valid_rows
                FROM klines
                WHERE symbol=? AND available_ms>=? AND available_ms<?
                """,
                (sym, win.start_ms, win.end_ms),
            ).fetchone()
            all_tot = int(row_all["total_rows"] or 0)
            all_val = int(row_all["valid_rows"] or 0)
            overall_all_frames_total += all_tot
            overall_all_frames_valid += all_val

            part_total += tot
            part_non_null += nn
            part_valid += vf
            part_gaps += cadence_gaps
            pct = (D(vf) * D(100) / D(tot)) if tot > 0 else ZERO
            by_sym[sym] = {
                "h4_rows": tot,
                "h4_non_null_tbqv": nn,
                "h4_valid_flow_rows": vf,
                "h4_valid_flow_pct": format(pct.quantize(D("0.0001")), "f"),
                "h4_cadence_gaps": cadence_gaps,
                "all_frames_rows": all_tot,
                "all_frames_valid_flow_rows": all_val,
            }

        overall_4h_total += part_total
        overall_4h_non_null_tbqv += part_non_null
        overall_4h_valid_flow += part_valid
        overall_4h_cadence_gaps += part_gaps
        part_pct = (D(part_valid) * D(100) / D(part_total)) if part_total > 0 else ZERO
        per_partition_4h[part_name] = {
            "window_start_ms": win.start_ms,
            "window_end_ms": win.end_ms,
            "h4_rows": part_total,
            "h4_non_null_tbqv": part_non_null,
            "h4_valid_flow_rows": part_valid,
            "h4_valid_flow_pct": format(part_pct.quantize(D("0.0001")), "f"),
            "h4_cadence_gaps": part_gaps,
            "by_symbol": by_sym,
        }

    overall_4h_pct = (
        D(overall_4h_valid_flow) * D(100) / D(overall_4h_total) if overall_4h_total > 0 else ZERO
    )
    overall_all_pct = (
        D(overall_all_frames_valid) * D(100) / D(overall_all_frames_total)
        if overall_all_frames_total > 0
        else ZERO
    )
    return {
        "h4_total_rows": overall_4h_total,
        "h4_non_null_tbqv_rows": overall_4h_non_null_tbqv,
        "h4_valid_flow_rows": overall_4h_valid_flow,
        "h4_valid_flow_pct": overall_4h_pct,
        "h4_cadence_gaps": overall_4h_cadence_gaps,
        "all_frames_total_rows": overall_all_frames_total,
        "all_frames_valid_flow_rows": overall_all_frames_valid,
        "all_frames_valid_flow_pct": overall_all_pct,
        "by_partition": per_partition_4h,
    }


@exact
def run_n2_precut_l1_feasibility_scan(
    db_path: str | Path = DEFAULT_DEV_SQLITE_PATH,
    *,
    symbols: Sequence[str] = DEFAULT_UNIVERSE,
    spec: N2FundingCarrySpec = DEFAULT_N2_SPEC,
    instruments: Mapping[str, InstrumentModel] = N2_CANONICAL_INSTRUMENTS,
    cost_model: CostModel = N2_BASE_COSTS,
) -> dict[str, Any]:
    """Run strictly pre-cut, 0-trial, 0-outcome L1 data readiness & signal eligibility scan.

    Loads ONLY ``1d``, ``4h`` klines and ``funding`` from ``DEV_ONLY`` SQLite
    (``mode=ro&immutable=1``, ``available_ms < 2026-05-01T00:00:00Z``). Never loads
    OI, never touches ``final_holdout.sqlite``, and never computes forward returns or PnL.
    """
    resolved = _assert_dev_only_sqlite(db_path)
    ordered_symbols = tuple(sorted(set(symbols)))
    if not ordered_symbols:
        raise ResearchError("At least one symbol is required")

    windows = n2_canonical_partition_windows(purge_embargo_hours=spec.purge_embargo_hours)
    boundary_violations = 0
    ordered_wins = [windows[name] for name in ALL_PARTITION_NAMES]
    for idx in range(len(ordered_wins)):
        w = ordered_wins[idx]
        if w.end_ms > HOLDOUT_START_MS or w.start_ms >= w.end_ms:
            boundary_violations += 1
        if idx > 0 and w.start_ms - ordered_wins[idx - 1].end_ms < 2 * spec.purge_embargo_hours * HOUR:
            boundary_violations += 1
    if HOLDOUT_START_MS - ordered_wins[-1].end_ms < spec.purge_embargo_hours * HOUR:
        boundary_violations += 1

    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        found_app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if found_app_id == SEALED_APP_ID or found_app_id != APP_ID:
            raise ResearchError(f"HOLDOUT_LOCKED or invalid app_id={hex(found_app_id)}")

        meta = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM store_metadata").fetchall()
        }
        role = meta.get("role", DEV_ONLY)
        if role != DEV_ONLY:
            raise ResearchError(f"HOLDOUT_LOCKED: expected role={DEV_ONLY!r}, got {role!r}")
        store_end_ms = int(meta["end_ms"]) if "end_ms" in meta else HOLDOUT_START_MS
        if store_end_ms > HOLDOUT_START_MS:
            raise ResearchError(f"HOLDOUT_LOCKED: store_end_ms={store_end_ms} > {HOLDOUT_START_MS}")

        # Verify zero post-holdout rows
        post_k = conn.execute(
            "SELECT COUNT(*) FROM klines WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        post_f = conn.execute(
            "SELECT COUNT(*) FROM funding WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        if post_k > 0 or post_f > 0:
            raise ResearchError(
                f"HOLDOUT_LOCKED: post-cutoff rows found (klines={post_k}, funding={post_f})"
            )

        # 1. Data readiness & taker_buy_quote_volume completeness audit
        flow_readiness = _audit_klines_flow_readiness(
            conn, symbols=ordered_symbols, windows=windows
        )

        # 2. Load strictly pre-cut 1d, 4h klines and funding (ZERO oi, ZERO holdout)
        tapes: dict[str, MarketTape] = {}
        max_observed_ms = 0
        funding_cadence_audit: dict[str, Any] = {}
        for sym in ordered_symbols:
            bars_by_frame: dict[str, tuple[Kline, ...]] = {}
            for frame in ("1d", "4h"):
                rows = conn.execute(
                    "SELECT * FROM klines WHERE symbol=? AND frame=? "
                    "AND available_ms>=? AND available_ms<? ORDER BY available_ms",
                    (sym, frame, WARMUP_START_MS, HOLDOUT_START_MS),
                ).fetchall()
                decoded = tuple(_decode("klines", r) for r in rows)
                if decoded:
                    if decoded[-1].available_ms >= HOLDOUT_START_MS:
                        boundary_violations += 1
                    max_observed_ms = max(max_observed_ms, decoded[-1].available_ms)
                bars_by_frame[frame] = decoded

            f_rows = conn.execute(
                "SELECT * FROM funding WHERE symbol=? AND available_ms>=? AND available_ms<? "
                "ORDER BY available_ms",
                (sym, WARMUP_START_MS, HOLDOUT_START_MS),
            ).fetchall()
            decoded_funding = tuple(_decode("funding", r) for r in f_rows)
            cadence = Cadence()
            missing_settlements = 0
            for f_item in decoded_funding:
                if f_item.available_ms >= HOLDOUT_START_MS:
                    boundary_violations += 1
                missing_settlements += cadence.observe(f_item.event_ms, f_item.interval_hours)
            if decoded_funding:
                max_observed_ms = max(max_observed_ms, decoded_funding[-1].available_ms)
            funding_cadence_audit[sym] = {
                "funding_rows": len(decoded_funding),
                "missing_cadence_settlements": missing_settlements,
                "first_ms": decoded_funding[0].funding_time_ms if decoded_funding else None,
                "last_ms": decoded_funding[-1].funding_time_ms if decoded_funding else None,
            }
            tapes[sym] = MarketTape(
                symbol=sym,
                bars=MappingProxyType(bars_by_frame),
                funding=decoded_funding,
                oi=(),
            )
    finally:
        conn.close()

    # 3. Causal bar-close & OI invariance verification on first WF1 checkpoint
    wf1_win = windows["WF1"]
    invariance_sym = ordered_symbols[0]
    inv_tape = tapes[invariance_sym]
    wf1_4h = [b.close_ms for b in inv_tape.bars["4h"] if wf1_win.start_ms <= b.close_ms < wf1_win.end_ms]
    if not wf1_4h:
        raise ResearchError("No 4h bars available in WF1 for causal invariance check")
    inv_decision_ms = wf1_4h[len(wf1_4h) // 2]
    inv_instrument = instruments.get(invariance_sym, DEFAULT_INSTRUMENT)
    inv_report = verify_causal_bar_close_invariance(
        lambda: N2FundingCarryStrategy(
            spec=spec, instrument=inv_instrument, cost_model=cost_model
        ),
        symbol=invariance_sym,
        bars_by_frame=inv_tape.bars,
        funding=inv_tape.funding,
        decision_ms=inv_decision_ms,
        verify_oi_invariance=True,
    )
    causal_invariance_pass = bool(
        inv_report.future_bar_invariance_ok
        and inv_report.unclosed_bar_rejected_ok
        and inv_report.oi_invariance_ok
    )

    # 4. Pre-cut signal/opportunity funnel scan (strictly DEV vs WF1-WF6 separated)
    partition_funnels: dict[str, Any] = {}
    dev_raw_records: list[PreCutOpportunityRecord] = []
    dev_debounced_records: list[PreCutOpportunityRecord] = []
    wf_raw_records: list[PreCutOpportunityRecord] = []
    wf_debounced_records: list[PreCutOpportunityRecord] = []
    entry_delay_ms = WIDTH_5M  # +5m entry delay for complete-in-window right-boundary guard

    for part_name in ALL_PARTITION_NAMES:
        win = windows[part_name]
        part_raw: list[PreCutOpportunityRecord] = []
        part_stats = {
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
        by_symbol_counts: dict[str, dict[str, int]] = {}

        for sym in ordered_symbols:
            tape = tapes[sym]
            strat = N2FundingCarryStrategy(
                spec=spec,
                instrument=instruments.get(sym, DEFAULT_INSTRUMENT),
                cost_model=cost_model,
            )
            sym_counts = {
                "total_4h_bars": 0,
                "funding_dislocation_bars": 0,
                "flow_exhaustion_bars": 0,
                "raw_eligible_4h_signals": 0,
                "raw_long": 0,
                "raw_short": 0,
                "debounced_120h_opportunities": 0,
                "debounced_long": 0,
                "debounced_short": 0,
            }
            h4_in_win = [
                bar
                for bar in tape.bars["4h"]
                if win.start_ms <= bar.close_ms < win.end_ms and bar.close_ms % WIDTH_4H == 0
            ]
            for bar in h4_in_win:
                t_ms = bar.close_ms
                part_stats["total_4h_bars"] += 1
                sym_counts["total_4h_bars"] += 1
                try:
                    market = tape.slice(t_ms, warmup_bars=dict(N2_WARMUP_BARS))
                except ResearchError:
                    part_stats["warmup_or_gap_rejected"] += 1
                    continue
                diag = strat.evaluate_with_diagnostics(market)
                if any(
                    r.startswith(("FEATURE_WARMUP", "DATA_GAP", "MISSING_FUNDING", "STALE_FUNDING"))
                    for r in diag.reasons
                ):
                    part_stats["warmup_or_gap_rejected"] += 1
                    continue
                if "EXCLUDED_STATE_F_SHOCK_DISLOCATION" in diag.reasons:
                    part_stats["shock_state_f_rejected"] += 1
                    continue
                if any(r.startswith("EXCLUDED_REGIME:") for r in diag.reasons):
                    part_stats["warmup_or_gap_rejected"] += 1
                    continue
                if "MISSING_TAKER_FLOW_DATA" in diag.reasons:
                    part_stats["missing_taker_flow_rejected"] += 1
                    continue

                part_stats["non_shock_valid_4h_bars"] += 1
                feat = diag.features
                if feat is not None and feat.funding_candidate_direction is not None:
                    sym_counts["funding_dislocation_bars"] += 1
                    if feat.funding_candidate_direction == "SHORT":
                        part_stats["funding_dislocation_short_bars"] += 1
                    else:
                        part_stats["funding_dislocation_long_bars"] += 1
                    if feat.flow_exhaustion_ok:
                        part_stats["flow_exhaustion_confirmed_bars"] += 1
                        sym_counts["flow_exhaustion_bars"] += 1

                if diag.code == "EXECUTABLE" and diag.decisions and diag.decisions[0].intent:
                    part_stats["raw_executable_4h_bars"] += 1
                    # Pre-cut right-boundary censoring guard (120h + 5m delay < win.end_ms)
                    if t_ms + entry_delay_ms + spec.max_hold_ms >= win.end_ms:
                        part_stats["right_boundary_censored_4h_bars"] += 1
                        continue
                    part_stats["precut_eligible_raw_4h_signals"] += 1
                    intent = diag.decisions[0].intent
                    assert feat is not None and diag.direction is not None
                    rec = PreCutOpportunityRecord(
                        partition=part_name,
                        symbol=sym,
                        decision_ms=t_ms,
                        direction=diag.direction,
                        regime_state=feat.regime_state,
                        r_24h=feat.r_24h,
                        z_30d=feat.z_30d,
                        delta_tbr=feat.delta_tbr if feat.delta_tbr is not None else ZERO,
                        signal_id=intent.entry.signal_id,
                    )
                    part_raw.append(rec)
                    sym_counts["raw_eligible_4h_signals"] += 1
                    if diag.direction == "LONG":
                        sym_counts["raw_long"] += 1
                    else:
                        sym_counts["raw_short"] += 1

            by_symbol_counts[sym] = sym_counts

        part_debounced = _debounce_per_symbol_120h(part_raw, horizon_ms=spec.max_hold_ms)
        for rec in part_debounced:
            by_symbol_counts[rec.symbol]["debounced_120h_opportunities"] += 1
            if rec.direction == "LONG":
                by_symbol_counts[rec.symbol]["debounced_long"] += 1
            else:
                by_symbol_counts[rec.symbol]["debounced_short"] += 1

        part_clusters_120h = _count_120h_clusters(part_debounced)
        partition_funnels[part_name] = {
            "window_start_ms": win.start_ms,
            "window_end_ms": win.end_ms,
            **part_stats,
            "precut_eligible_debounced_120h_opportunities": len(part_debounced),
            "debounced_long": sum(1 for r in part_debounced if r.direction == "LONG"),
            "debounced_short": sum(1 for r in part_debounced if r.direction == "SHORT"),
            "raw_long": sum(1 for r in part_raw if r.direction == "LONG"),
            "raw_short": sum(1 for r in part_raw if r.direction == "SHORT"),
            "cluster_count_120h_connected_gap": part_clusters_120h,
            "by_symbol": by_symbol_counts,
        }

        if part_name == DEV_PARTITION_NAME:
            dev_raw_records.extend(part_raw)
            dev_debounced_records.extend(part_debounced)
        else:
            wf_raw_records.extend(part_raw)
            wf_debounced_records.extend(part_debounced)

    # 5. Aggregate strictly separated DEV vs WF1-WF6 summaries
    wf_debounced_count = len(wf_debounced_records)
    wf_raw_count = len(wf_raw_records)
    wf_active_folds = sum(
        1
        for fold in WF_PARTITION_NAMES
        if partition_funnels[fold]["precut_eligible_debounced_120h_opportunities"] > 0
    )
    wf_symbols_with_opps = sorted({r.symbol for r in wf_debounced_records})
    wf_active_symbols = len(wf_symbols_with_opps)
    wf_cluster_count_120h = _count_120h_clusters(wf_debounced_records)
    wf_cluster_count_raw_120h = _count_120h_clusters(wf_raw_records)
    dev_cluster_count_120h = _count_120h_clusters(dev_debounced_records)

    wf_by_symbol = {
        sym: {
            "raw_eligible_4h_signals": sum(1 for r in wf_raw_records if r.symbol == sym),
            "debounced_120h_opportunities": sum(1 for r in wf_debounced_records if r.symbol == sym),
            "debounced_long": sum(
                1 for r in wf_debounced_records if r.symbol == sym and r.direction == "LONG"
            ),
            "debounced_short": sum(
                1 for r in wf_debounced_records if r.symbol == sym and r.direction == "SHORT"
            ),
        }
        for sym in ordered_symbols
    }

    # 6. Pragmatic L1 Pass/Stop Gate (WF1-WF6 ONLY; DEV diagnostic only)
    gate_checks = {
        "taker_flow_completeness_ge_99_5_pct": (
            flow_readiness["h4_valid_flow_pct"] >= L1_MIN_TAKER_FLOW_COMPLETENESS_PCT
            and flow_readiness["all_frames_valid_flow_pct"] >= L1_MIN_TAKER_FLOW_COMPLETENESS_PCT
        ),
        "causal_invariance_pass": causal_invariance_pass,
        "wf_debounced_120h_opportunities_ge_15": wf_debounced_count >= L1_MIN_WF_OPPORTUNITIES,
        "wf_active_folds_ge_3_of_6": wf_active_folds >= L1_MIN_WF_FOLDS,
        "wf_active_symbols_ge_2_of_3": wf_active_symbols >= L1_MIN_WF_SYMBOLS,
        "wf_clusters_120h_ge_10": wf_cluster_count_120h >= L1_MIN_WF_CLUSTERS_120H,
        "boundary_violations_eq_0": boundary_violations == 0,
    }
    l1_pass = all(gate_checks.values())
    verdict = L1_VERDICT_PASS if l1_pass else L1_VERDICT_FAIL
    recommendation = (
        "READY_FOR_FUTURE_PLUS_1_TRIAL_STAGE2A_GRANT"
        if l1_pass
        else "CLOSE_N2_AT_ZERO_TRIAL_COST_AND_PIVOT_TO_N3_XS_MOM_VOL_PARITY_120H_V1"
    )

    report: dict[str, Any] = {
        "schema_version": N2_SCHEMA_VERSION,
        "strategy_id": spec.strategy_id,
        "mechanism_class": spec.mechanism_class,
        "spec_sha256": spec.spec_sha256,
        "horizon_hours": spec.max_hold_hours,
        "purge_embargo_hours": spec.purge_embargo_hours,
        "trials_spent": 0,
        "forward_returns_computed": 0,
        "pnl_computed": 0,
        "holdout_status": "LOCKED",
        "holdout_reads": 0,
        "oi_rows_read": 0,
        "db_path": str(resolved),
        "store_role": role,
        "store_end_ms": store_end_ms,
        "max_observed_available_ms": max_observed_ms,
        "boundary_violations": boundary_violations,
        "estimand_disclosure": (
            "ALPHA-01 HONEST L1 ESTIMAND: Counts measure pre-cut causal 4H signal "
            "eligibility (both raw 4H signals and conservative 120h per-symbol "
            "debounced non-overlapping opportunities), NOT realized complete fills "
            "or forward returns. No syscall-level physical-zero-read certification is claimed."
        ),
        "data_readiness": {
            "h4_total_rows": flow_readiness["h4_total_rows"],
            "h4_non_null_tbqv_rows": flow_readiness["h4_non_null_tbqv_rows"],
            "h4_valid_flow_rows": flow_readiness["h4_valid_flow_rows"],
            "h4_valid_flow_pct": format(
                flow_readiness["h4_valid_flow_pct"].quantize(D("0.0001")), "f"
            ),
            "h4_cadence_gaps": flow_readiness["h4_cadence_gaps"],
            "all_frames_total_rows": flow_readiness["all_frames_total_rows"],
            "all_frames_valid_flow_rows": flow_readiness["all_frames_valid_flow_rows"],
            "all_frames_valid_flow_pct": format(
                flow_readiness["all_frames_valid_flow_pct"].quantize(D("0.0001")), "f"
            ),
            "by_partition": flow_readiness["by_partition"],
            "funding_cadence": funding_cadence_audit,
        },
        "causal_invariance": {
            "pass": causal_invariance_pass,
            "symbol": inv_report.symbol,
            "decision_ms": inv_report.decision_ms,
            "future_bar_invariance_ok": inv_report.future_bar_invariance_ok,
            "unclosed_bar_rejected_ok": inv_report.unclosed_bar_rejected_ok,
            "oi_invariance_ok": inv_report.oi_invariance_ok,
            "baseline_decision_sha256": inv_report.baseline_decision_sha256,
        },
        "dev_summary_diagnostic_only": {
            "raw_eligible_4h_signals": len(dev_raw_records),
            "debounced_120h_opportunities": len(dev_debounced_records),
            "debounced_long": sum(1 for r in dev_debounced_records if r.direction == "LONG"),
            "debounced_short": sum(1 for r in dev_debounced_records if r.direction == "SHORT"),
            "cluster_count_120h_connected_gap": dev_cluster_count_120h,
            "by_symbol": partition_funnels[DEV_PARTITION_NAME]["by_symbol"],
        },
        "wf1_wf6_summary_gate_basis": {
            "raw_eligible_4h_signals": wf_raw_count,
            "debounced_120h_opportunities": wf_debounced_count,
            "debounced_long": sum(1 for r in wf_debounced_records if r.direction == "LONG"),
            "debounced_short": sum(1 for r in wf_debounced_records if r.direction == "SHORT"),
            "raw_long": sum(1 for r in wf_raw_records if r.direction == "LONG"),
            "raw_short": sum(1 for r in wf_raw_records if r.direction == "SHORT"),
            "active_folds_of_6": wf_active_folds,
            "active_symbols_of_3": wf_active_symbols,
            "active_symbol_list": wf_symbols_with_opps,
            "cluster_count_120h_connected_gap": wf_cluster_count_120h,
            "cluster_count_120h_raw_signals": wf_cluster_count_raw_120h,
            "by_symbol": wf_by_symbol,
        },
        "partition_funnels": partition_funnels,
        "l1_gate_checks": gate_checks,
        "l1_verdict": verdict,
        "recommendation": recommendation,
    }
    report["report_sha256"] = domain_digest(N2_REPORT_DOMAIN, report)
    return report
