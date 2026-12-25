"""Reusable causal bridge from R22 MarketRecord/ProjectedStream to lifecycle.replay.

This module connects S1-B market projections (``r22.market``) to the S1-A single-instrument
lifecycle kernel (``r22.lifecycle``) without modifying ``market.py``, ``lifecycle.py``, or
WP1 ``v2/`` code and without introducing any exchange gateway or production runtime
dependency.

Key invariants enforced:
  - Separate exact raw/mark-price Decimal preservation from order/trade tick validation
    (P1-01): mark and spot observations are NEVER rounded or forced onto the order tick
    grid; effective-dated order filters apply ONLY when generating/sizing orders.
  - Unique globally deterministic ``Record.source`` IDs across all sub-bar probes,
    funding settlements, bar closes, and lagged decision records.
  - Certified DEV data quality (``CERTIFIED_DEV`` / ``CERTIFIED_DEV_SCENARIO``) is
    never mislabeled ``SYNTHETIC``.
  - Explicit DATA-03 open-window vs DATA-04 availability-window leading-history
    alignment (S1-B advisory B1) and in-memory pre-slicing (advisory B2).
  - Single-use strictly causal shared per-bar liquidity budget (P1-03): for every bar
    ``k > 0``, bar budget ``B_k`` uses ONLY prior completed bar ``k - 1`` volume
    (zero current-bar volume lookahead; ``B_0 = 0`` unless an explicit synthetic
    ``capacity_override`` is provided). Capacity is consumed once across ``OPEN``,
    ``EXIT``, ``PROTECTIVE``, ``FORCED``, and ``TERMINAL`` fills and audited across
    ALL five phases; any forced or terminal overflow is counted in
    ``capacity_overdraw_violations`` and sets ``capacity_overflow_unresolved=True``.
  - Explicit intrabar probe ordering declaration (``LOW_THEN_HIGH`` / ``HIGH_THEN_LOW``).
  - Gap preservation: spot halts are masked without forward-fill; missing marks are
    never substituted with traded closes and any exposure crossing a mark gap is
    explicitly flagged as unresolved.
  - Exact chronology under availability lag, next-feasible activation, known vs
    ambiguous off-grid funding/protective ordering (``PROTECTIVE_FIRST`` vs
    ``FUNDING_FIRST``), pending cancellation before opposite target changes, residual
    protection, and terminal flatten strictly before ``HOLDOUT_CUTOFF_MS``.
  - Decomposed execution costs (fee, spread proxy, slippage, forced gap, funding)
    with zero double-counting and exact Decimal conservation parity with S1.
  - Dual-view evaluation: conditional/common-state opportunity comparison AND
    complete independent account comparator reporting (including consistently costed
    executable 1x passive buy-and-hold account vs explicitly labeled price-only ratio).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_DOWN, Decimal
from types import MappingProxyType
from typing import Any, Literal

import pandas as pd

from .._common import DAY, ZERO, D, ResearchError, decimal, exact
from ..ml_data.contracts import FRAME_MS
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from ..v2.economics import Posting
from .lifecycle import (
    Cancel,
    Execution,
    Intent,
    Observation,
    Quality,
    Record,
    Scenario,
    State,
    Step,
    Terms,
    replay,
)
from .market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    EffectiveInstrumentFilter,
    InstrumentFilterSchedule,
    MarketRecord,
    ProjectedStream,
    TermBasis,
    align_causal_streams,
    enforce_dev_window,
    project_memory_stream,
)

BPS_SCALE = D("10000")
DEFAULT_CAPACITY_FRACTION = D("0.10")
BTC_TICK_TRANSITION_MS = 1_651_363_200_000  # 2022-05-01T00:00:00Z (S1-B observed 0.01->0.10 proxy)

BarExecutionMode = Literal["NEXT_OPEN_OR_CLOSE", "CLOSE_ONLY"]
ReferenceBasis = Literal["BAR_PRICE", "QUOTE_ASK_BID"]
CapacityBudgetMode = Literal["SHARED_CONSERVATIVE_BAR_BUDGET"]
IntrabarProbeOrder = Literal["LOW_THEN_HIGH", "HIGH_THEN_LOW"]
OpportunityDisposition = Literal[
    "FILLED",
    "MISSED_NO_RETEST",
    "DECLINED_SPOT_UNSUPPORTED",
    "DECLINED_SPOT_HALT",
    "DISPLACED_OCCUPIED",
    "REJECTED_MARGIN",
    "CANCELLED_PENDING",
    "INVALIDATED_BEFORE_ENTRY",
    "EXPIRED_UNFILLED",
]


# Effective-dated PROXY_ASSUMPTION order filter schedules reflecting S1-B observed precision.
# Order generation uses these schedules (tick, lot, min_qty, min_notional); raw mark/spot
# observations are NEVER rounded to order tick.
DEFAULT_R22_ORDER_FILTER_SCHEDULES: Mapping[str, InstrumentFilterSchedule] = MappingProxyType(
    {
        "BTCUSDT": InstrumentFilterSchedule(
            "BTCUSDT",
            (
                EffectiveInstrumentFilter(
                    instrument="BTCUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=BTC_TICK_TRANSITION_MS,
                    tick_size=D("0.01"),
                    lot_step=D("0.001"),
                    min_qty=D("0.001"),
                    min_notional=D("50"),
                    maker_fee_bps=D("2.0"),
                    taker_fee_bps=D("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "S1-B observed 0.01-grid BTCUSDT perp bars in 2021-12..2022-04; "
                        "historical Binance USD-M effective notices remain unverified (E1)"
                    ),
                ),
                EffectiveInstrumentFilter(
                    instrument="BTCUSDT",
                    effective_from_ms=BTC_TICK_TRANSITION_MS,
                    effective_to_ms=None,
                    tick_size=D("0.10"),
                    lot_step=D("0.001"),
                    min_qty=D("0.001"),
                    min_notional=D("50"),
                    maker_fee_bps=D("2.0"),
                    taker_fee_bps=D("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "Reference profile from quant_research.v2.contracts.INSTRUMENTS "
                        "(0.10 tick from 2022-05-01 proxy; exact notice dates unverified)"
                    ),
                ),
            ),
        ),
        "ETHUSDT": InstrumentFilterSchedule(
            "ETHUSDT",
            (
                EffectiveInstrumentFilter(
                    instrument="ETHUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=None,
                    tick_size=D("0.01"),
                    lot_step=D("0.001"),
                    min_qty=D("0.001"),
                    min_notional=D("20"),
                    maker_fee_bps=D("2.0"),
                    taker_fee_bps=D("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "S1-B verified 0 off-0.01 ETHUSDT kline bars across DEV; "
                        "historical Binance USD-M lot/min-notional/fee notices unverified (E1)"
                    ),
                ),
            ),
        ),
    }
)


@dataclass(frozen=True, slots=True)
class DecisionWindowSpec:
    """Exact window alignment for DATA-03 open-time vs DATA-04 availability-time."""

    eval_start_ms: int
    eval_end_ms: int
    frame: str
    frame_ms: int
    leading_bars: int
    data03_start_ms: int
    data03_end_ms: int
    data04_start_ms: int
    data04_end_ms: int
    cutoff_ms: int = DEV_CUTOFF_MS


def resolve_source_windows(
    *,
    eval_start_ms: int,
    eval_end_ms: int,
    frame: str,
    leading_bars: int = 0,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> DecisionWindowSpec:
    """Resolve aligned leading-history windows across DATA-03 and DATA-04 (B1).

    DATA-03 klines filter on ``open_ms in [start, end)`` whereas DATA-04 features
    filter on ``available_ms == close_ms in [start, end)``. To cover the same
    ``leading_bars`` closed bars before ``eval_start_ms``, DATA-03 must start one
    bar earlier than DATA-04's availability start (clamped to ``dev_start_ms``).
    """
    if frame not in FRAME_MS:
        raise ResearchError(f"Unsupported bar frame: {frame!r}")
    if type(leading_bars) is not int or leading_bars < 0:
        raise ResearchError("leading_bars must be a non-negative integer")
    ev_s, ev_e = enforce_dev_window(
        eval_start_ms, eval_end_ms, dev_start_ms=dev_start_ms, cutoff_ms=cutoff_ms
    )
    width_ms = FRAME_MS[frame]
    data04_start = max(dev_start_ms + width_ms, ev_s - leading_bars * width_ms)
    data03_start = max(dev_start_ms, data04_start - width_ms)
    return DecisionWindowSpec(
        eval_start_ms=ev_s,
        eval_end_ms=ev_e,
        frame=frame,
        frame_ms=width_ms,
        leading_bars=leading_bars,
        data03_start_ms=data03_start,
        data03_end_ms=ev_e,
        data04_start_ms=data04_start,
        data04_end_ms=ev_e,
        cutoff_ms=cutoff_ms,
    )


def preslice_memory_frame(
    df: pd.DataFrame,
    *,
    time_col: str,
    start_ms: int,
    end_ms: int,
) -> pd.DataFrame:
    """Pre-slice an in-memory fixture DataFrame strictly to ``[start_ms, end_ms)`` (B2)."""
    if time_col not in df.columns:
        raise ResearchError(f"Missing time column {time_col!r} for memory pre-slice")
    if df.empty:
        return df.copy()
    ts = pd.to_numeric(df[time_col], errors="raise").astype("int64")
    mask = (ts >= int(start_ms)) & (ts < int(end_ms))
    return df.loc[mask].sort_values(time_col, kind="mergesort").reset_index(drop=True)


@dataclass(frozen=True, slots=True)
class ExecutionCostSpec:
    """Decomposed bar/quote execution cost specification without double-counting."""

    name: str
    taker_fee_bps: Decimal
    half_spread_bps: Decimal
    slippage_bps: Decimal
    forced_gap_bps: Decimal
    term_basis: TermBasis = "PROXY_ASSUMPTION"
    reference_basis: ReferenceBasis = "BAR_PRICE"

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ResearchError("ExecutionCostSpec requires non-empty name")
        for val in (
            self.taker_fee_bps,
            self.half_spread_bps,
            self.slippage_bps,
            self.forced_gap_bps,
        ):
            if decimal(val) < 0:
                raise ResearchError("Execution cost bps components must be non-negative")
        if self.reference_basis == "QUOTE_ASK_BID" and self.half_spread_bps != 0:
            raise ResearchError(
                "Spread is already embedded in QUOTE_ASK_BID reference; "
                "half_spread_bps must be 0 to prevent double-counting"
            )
        if (self.half_spread_bps + self.slippage_bps + self.forced_gap_bps) >= BPS_SCALE:
            raise ResearchError("Total impact + forced gap must remain below 100%")

    @property
    @exact
    def total_impact_bps(self) -> Decimal:
        return self.half_spread_bps + self.slippage_bps

    @exact
    def to_lifecycle_execution(self) -> Execution:
        return Execution(
            fee_rate=self.taker_fee_bps / BPS_SCALE,
            impact=self.total_impact_bps / BPS_SCALE,
            forced_gap=self.forced_gap_bps / BPS_SCALE,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "taker_fee_bps": str(self.taker_fee_bps),
            "half_spread_bps": str(self.half_spread_bps),
            "slippage_bps": str(self.slippage_bps),
            "total_impact_bps": str(self.total_impact_bps),
            "forced_gap_bps": str(self.forced_gap_bps),
            "term_basis": self.term_basis,
            "reference_basis": self.reference_basis,
        }


BASE_PROXY_COST = ExecutionCostSpec(
    name="BASE_PROXY",
    taker_fee_bps=D("5.0"),
    half_spread_bps=D("1.0"),
    slippage_bps=D("0.5"),
    forced_gap_bps=D("300.0"),
    term_basis="PROXY_ASSUMPTION",
    reference_basis="BAR_PRICE",
)

ADVERSE_PROXY_COST = ExecutionCostSpec(
    name="ADVERSE_PROXY",
    taker_fee_bps=D("5.0"),
    half_spread_bps=D("2.5"),
    slippage_bps=D("2.5"),
    forced_gap_bps=D("500.0"),
    term_basis="PROXY_ASSUMPTION",
    reference_basis="BAR_PRICE",
)

COST_SCENARIO_CATALOG: Mapping[str, ExecutionCostSpec] = MappingProxyType(
    {
        BASE_PROXY_COST.name: BASE_PROXY_COST,
        ADVERSE_PROXY_COST.name: ADVERSE_PROXY_COST,
    }
)


def map_record_quality(
    source_backend: str,
    *,
    term_basis: TermBasis = "PROXY_ASSUMPTION",
) -> Quality:
    """Map S1-B source backend & term basis to an honest lifecycle Record.quality."""
    if source_backend == "memory":
        return "SYNTHETIC"
    if source_backend in ("data03_r2_parquet", "data04_v2_feature_store"):
        return (
            "CERTIFIED_DEV" if term_basis == "VERIFIED_EXCHANGE_SPEC" else "CERTIFIED_DEV_SCENARIO"
        )
    raise ResearchError(
        f"Unsupported source_backend for lifecycle quality mapping: {source_backend!r}"
    )


def _to_exact_decimal(val: Any) -> Decimal:
    """Convert raw numeric observation to exact Decimal without rounding or grid coercion."""
    if val is None or isinstance(val, bool):
        raise ResearchError("Missing or invalid numeric observation")
    if isinstance(val, Decimal):
        return decimal(val)
    if isinstance(val, str):
        return decimal(val.strip())
    if isinstance(val, (int, float)) or hasattr(val, "item"):
        raw = val.item() if hasattr(val, "item") else val
        if isinstance(raw, bool):
            raise ResearchError("Boolean is not a valid numeric observation")
        if isinstance(raw, float) and not math.isfinite(raw):
            raise ResearchError("Non-finite floating-point observation")
        d = D(str(raw))
        if not d.is_finite():
            raise ResearchError("Non-finite Decimal observation")
        return decimal(d)
    if pd.isna(val):
        raise ResearchError("Missing numeric observation")
    raise ResearchError(f"Unsupported numeric type: {type(val).__name__}")


def _to_exact_positive_decimal(val: Any) -> Decimal:
    """Convert raw mark/spot/market price to exact positive Decimal (NEVER rounded to tick)."""
    px = _to_exact_decimal(val)
    if px <= 0:
        raise ResearchError(f"Market/mark price must be strictly positive, got {px}")
    return px


def _to_exact_nonneg_decimal(val: Any) -> Decimal:
    """Convert volume/notional to exact non-negative Decimal."""
    if val is None or (isinstance(val, float) and math.isnan(val)) or pd.isna(val):
        return ZERO
    num = _to_exact_decimal(val)
    if num < 0:
        raise ResearchError(f"Volume/notional must be non-negative, got {num}")
    return num


def _to_tradable_decimal_price(val: Any, tick: Decimal) -> Decimal:
    """Convert tradable perpetual execution price to exact Decimal and assert it lies on ``tick``."""
    px = _to_exact_positive_decimal(val)
    if px % tick != 0:
        raise ResearchError(
            f"Observed tradable price {px} is not a positive multiple of tick {tick}"
        )
    return px


def _to_decimal_rate(val: Any) -> Decimal:
    return _to_exact_decimal(val)


@exact
def quantize_lot_down(qty: Decimal, lot: Decimal) -> Decimal:
    """Floor an unsigned coin quantity onto ``lot`` without ever rounding up."""
    q = decimal(qty)
    step = decimal(lot)
    if q <= 0 or step <= 0:
        return ZERO
    units = (q / step).to_integral_value(rounding=ROUND_DOWN)
    return units * step


@exact
def quantize_price_adverse(price: Decimal, tick: Decimal, *, side: int) -> Decimal:
    """Quantize a stop price onto ``tick`` conservatively away from entry.

    For a long stop (side=+1), floor down to the nearest tick.
    For a short stop (side=-1), ceil up to the nearest tick.
    """
    p = decimal(price)
    step = decimal(tick)
    if p <= 0 or step <= 0 or side not in (-1, 1):
        raise ResearchError("Invalid price, tick or side for stop quantization")
    units = p / step
    if side == 1:
        q_units = units.to_integral_value(rounding=ROUND_DOWN)
    else:
        floored = units.to_integral_value(rounding=ROUND_DOWN)
        q_units = floored if floored == units else floored + 1
    result = q_units * step
    if result <= 0:
        raise ResearchError("Quantized stop must be strictly positive")
    return result


@exact
def apply_effective_order_filter(
    *,
    instrument: str,
    ts_ms: int,
    raw_stop: Decimal,
    raw_qty: Decimal,
    ref_price: Decimal,
    side: int,
    base_terms: Terms,
    schedule: InstrumentFilterSchedule | None = None,
) -> tuple[Decimal, Decimal]:
    """Apply effective-dated order filters ONLY when generating an order (P1-01).

    Quantizes ``raw_stop`` onto effective ``tick_size`` (must be compatible with
    ``base_terms.tick``) and ``raw_qty`` down onto effective ``lot_step``, enforcing
    ``min_qty`` and ``min_notional``. Returns ``(stop_px, ZERO)`` if the order fails
    minimum quantity or notional filters.
    """
    eff_sched = schedule or DEFAULT_R22_ORDER_FILTER_SCHEDULES.get(instrument)
    eff = eff_sched.resolve(ts_ms) if eff_sched is not None else None
    order_tick = eff.tick_size if eff is not None else base_terms.tick
    order_lot = eff.lot_step if eff is not None else base_terms.lot
    if order_tick % base_terms.tick != 0:
        raise ResearchError(
            f"Effective order tick {order_tick} is finer than lifecycle base tick {base_terms.tick}"
        )
    if order_lot % base_terms.lot != 0:
        raise ResearchError(
            f"Effective order lot {order_lot} is finer than lifecycle base lot {base_terms.lot}"
        )
    stop_px = quantize_price_adverse(raw_stop, order_tick, side=side)
    qty = quantize_lot_down(raw_qty, order_lot)
    if eff is not None:
        if qty < eff.min_qty:
            return stop_px, ZERO
        if qty * decimal(ref_price) < eff.min_notional:
            return stop_px, ZERO
    return stop_px, qty


@dataclass(frozen=True, slots=True)
class BarObservationContext:
    """Causal per-bar market context delivered to a policy at ``available_ms``."""

    instrument: str
    frame: str
    frame_ms: int
    bar_index: int
    open_ms: int
    close_ms: int
    available_ms: int
    in_eval_window: bool
    is_warmup: bool
    gap_before: bool
    perp_open: Decimal
    perp_high: Decimal
    perp_low: Decimal
    perp_close: Decimal
    perp_volume: Decimal
    perp_quote_volume: Decimal
    mark_open: Decimal
    mark_high: Decimal
    mark_low: Decimal
    mark_close: Decimal
    spot_available: bool
    spot_gap_before: bool
    spot_open: Decimal | None = None
    spot_high: Decimal | None = None
    spot_low: Decimal | None = None
    spot_close: Decimal | None = None
    spot_volume: Decimal | None = None
    spot_quote_volume: Decimal | None = None
    extras: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class BarReplayBundle:
    """Ready-to-replay lifecycle tape + causal bar context + shared per-bar budgets."""

    instrument: str
    frame: str
    frame_ms: int
    eval_start_ms: int
    eval_end_ms: int
    quality: Quality
    provenance_tag: str
    records: tuple[Record, ...]
    funding_times: tuple[int, ...]
    context_by_source: Mapping[str, BarObservationContext]
    decision_sources: tuple[str, ...]
    bar_budgets_by_index: Mapping[int, Decimal]
    source_to_bar_index: Mapping[str, int]
    mark_gap_windows: tuple[tuple[int, int], ...]
    spot_missing_bar_close_ms: tuple[int, ...]
    unpriceable_funding_times: tuple[int, ...]
    off_grid_funding_collision_times: tuple[int, ...]
    bar_execution_mode: BarExecutionMode
    capacity_budget_mode: CapacityBudgetMode
    intrabar_probe_order: IntrabarProbeOrder
    observation_lag_ms: int


def _stream_from_market_records(
    records: Sequence[MarketRecord],
    *,
    dataset: str,
    frame: str,
    market_type: str,
    start_ms: int,
    end_ms: int,
    cutoff_ms: int,
) -> ProjectedStream:
    """Convert ``tuple[MarketRecord, ...]`` into a ``ProjectedStream`` cleanly."""
    if not records:
        raise ResearchError(f"Empty MarketRecord sequence for {dataset}/{frame}")
    first = records[0]
    rows: list[dict[str, Any]] = []
    for rec in records:
        if rec.instrument != first.instrument:
            raise ResearchError("Mixed instruments in MarketRecord sequence")
        row: dict[str, Any] = dict(rec.value)
        row["available_ms"] = rec.available_ms
        if dataset == "funding":
            row["funding_time_ms"] = rec.event_time_ms
        elif dataset == "oi_metrics":
            row["create_time_ms"] = rec.event_time_ms
        else:
            if rec.interval_open_ms is None or rec.interval_close_ms is None:
                raise ResearchError(
                    "Bar MarketRecord requires interval_open_ms and interval_close_ms"
                )
            row["open_ms"] = rec.interval_open_ms
            row["close_ms"] = rec.interval_close_ms
        rows.append(row)
    df = pd.DataFrame(rows)
    stream = project_memory_stream(
        df,
        instrument=first.instrument,
        dataset=dataset,
        frame=frame,
        market_type=market_type,
        start_ms=start_ms,
        end_ms=end_ms,
        availability_basis=first.provenance.availability_basis,
        cutoff_ms=cutoff_ms,
    )
    if first.provenance.source_backend != "memory":
        return ProjectedStream(
            instrument=stream.instrument,
            source=first.source,
            dataset=stream.dataset,
            frame=stream.frame,
            data=stream.data,
            provenance=first.provenance,
            diagnostics=stream.diagnostics,
            payload_columns=stream.payload_columns,
            time_unit=stream.time_unit,
        )
    return stream


def records_from_market_records(
    *,
    perp_records: Sequence[MarketRecord],
    mark_records: Sequence[MarketRecord],
    spot_records: Sequence[MarketRecord] | None = None,
    funding_records: Sequence[MarketRecord] | None = None,
    frame: str,
    eval_start_ms: int,
    eval_end_ms: int,
    terms: Terms,
    leading_bars: int = 0,
    term_basis: TermBasis = "PROXY_ASSUMPTION",
    bar_execution_mode: BarExecutionMode = "NEXT_OPEN_OR_CLOSE",
    capacity_budget_mode: CapacityBudgetMode = "SHARED_CONSERVATIVE_BAR_BUDGET",
    intrabar_probe_order: IntrabarProbeOrder = "LOW_THEN_HIGH",
    open_exec_offset_ms: int = 1_000,
    observation_lag_ms: int = 0,
    capacity_fraction: Decimal = DEFAULT_CAPACITY_FRACTION,
    strict_mark_coverage: bool = False,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> BarReplayBundle:
    """Bridge ``MarketRecord`` sequences directly into a ``BarReplayBundle``."""
    win = resolve_source_windows(
        eval_start_ms=eval_start_ms,
        eval_end_ms=eval_end_ms,
        frame=frame,
        leading_bars=leading_bars,
        cutoff_ms=cutoff_ms,
    )
    perp_stream = _stream_from_market_records(
        perp_records,
        dataset="klines",
        frame=frame,
        market_type="perp",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        cutoff_ms=cutoff_ms,
    )
    mark_stream = _stream_from_market_records(
        mark_records,
        dataset="mark_klines",
        frame=frame,
        market_type="perp",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        cutoff_ms=cutoff_ms,
    )
    spot_stream = (
        _stream_from_market_records(
            spot_records,
            dataset="klines",
            frame=frame,
            market_type="spot",
            start_ms=win.data03_start_ms,
            end_ms=win.data03_end_ms,
            cutoff_ms=cutoff_ms,
        )
        if spot_records is not None
        else None
    )
    funding_stream = (
        _stream_from_market_records(
            funding_records,
            dataset="funding",
            frame="settlement",
            market_type="perp",
            start_ms=win.data03_start_ms,
            end_ms=win.data03_end_ms,
            cutoff_ms=cutoff_ms,
        )
        if funding_records is not None
        else None
    )
    return build_bar_replay_bundle(
        perp_stream=perp_stream,
        mark_stream=mark_stream,
        spot_stream=spot_stream,
        funding_stream=funding_stream,
        eval_start_ms=eval_start_ms,
        eval_end_ms=eval_end_ms,
        terms=terms,
        term_basis=term_basis,
        bar_execution_mode=bar_execution_mode,
        capacity_budget_mode=capacity_budget_mode,
        intrabar_probe_order=intrabar_probe_order,
        open_exec_offset_ms=open_exec_offset_ms,
        observation_lag_ms=observation_lag_ms,
        capacity_fraction=capacity_fraction,
        strict_mark_coverage=strict_mark_coverage,
    )


def _extract_raw_bar_capacity(
    volume_raw: Any,
    *,
    lot: Decimal,
    fraction: Decimal,
    capacity_override: Decimal | None,
) -> Decimal:
    if capacity_override is not None:
        cap = quantize_lot_down(capacity_override, lot)
        if cap <= 0:
            raise ResearchError("capacity_override must be at least one lot")
        return cap
    vol = _to_exact_nonneg_decimal(volume_raw)
    if vol <= 0:
        return ZERO
    cap = quantize_lot_down(vol * fraction, lot)
    if cap == 0 and vol >= lot:
        cap = lot
    return cap


def _is_valid_number(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    if isinstance(val, (int, float)):
        return math.isfinite(float(val))
    return not pd.isna(val)


def build_bar_replay_bundle(
    *,
    perp_stream: ProjectedStream,
    mark_stream: ProjectedStream,
    spot_stream: ProjectedStream | None = None,
    funding_stream: ProjectedStream | None = None,
    extra_streams: Mapping[str, ProjectedStream] | None = None,
    eval_start_ms: int,
    eval_end_ms: int,
    terms: Terms,
    term_basis: TermBasis = "PROXY_ASSUMPTION",
    bar_execution_mode: BarExecutionMode = "NEXT_OPEN_OR_CLOSE",
    capacity_budget_mode: CapacityBudgetMode = "SHARED_CONSERVATIVE_BAR_BUDGET",
    intrabar_probe_order: IntrabarProbeOrder = "LOW_THEN_HIGH",
    open_exec_offset_ms: int = 1_000,
    observation_lag_ms: int = 0,
    capacity_fraction: Decimal = DEFAULT_CAPACITY_FRACTION,
    capacity_override: Decimal | None = None,
    strict_mark_coverage: bool = False,
    known_funding_sequences: Mapping[int, Scenario] | None = None,
) -> BarReplayBundle:
    """Compile causally aligned S1-B streams into an ordered ``lifecycle.Record`` tape.

    Preserves exact observed mark/spot Decimals without tick rounding (P1-01), enforces
    a non-anticipative single-use per-bar liquidity budget (P1-03), never substitutes
    traded closes for missing marks, and never forward-fills spot halts.
    """
    if perp_stream.dataset != "klines" or mark_stream.dataset != "mark_klines":
        raise ResearchError("build_bar_replay_bundle requires perp klines and mark_klines streams")
    if perp_stream.instrument != mark_stream.instrument:
        raise ResearchError("Perp and mark streams must share the same instrument")
    if perp_stream.frame != mark_stream.frame:
        raise ResearchError("Perp and mark streams must share the same bar frame")
    if perp_stream.frame not in FRAME_MS:
        raise ResearchError(f"Unsupported frame: {perp_stream.frame!r}")
    if capacity_budget_mode != "SHARED_CONSERVATIVE_BAR_BUDGET":
        raise ResearchError(f"Unsupported capacity_budget_mode: {capacity_budget_mode!r}")
    if intrabar_probe_order not in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
        raise ResearchError(f"Unsupported intrabar_probe_order: {intrabar_probe_order!r}")
    if type(open_exec_offset_ms) is not int or open_exec_offset_ms < 0:
        raise ResearchError("open_exec_offset_ms must be a non-negative integer")
    if type(observation_lag_ms) is not int or observation_lag_ms < 0:
        raise ResearchError("observation_lag_ms must be a non-negative integer")
    if decimal(capacity_fraction) <= 0 or capacity_fraction > 1:
        raise ResearchError("capacity_fraction must be in (0, 1]")

    cutoff = min(
        perp_stream.provenance.cutoff_ms, mark_stream.provenance.cutoff_ms, HOLDOUT_CUTOFF_MS
    )
    ev_s, ev_e = enforce_dev_window(eval_start_ms, eval_end_ms, cutoff_ms=cutoff)
    frame_ms = FRAME_MS[perp_stream.frame]
    if bar_execution_mode == "NEXT_OPEN_OR_CLOSE" and open_exec_offset_ms >= frame_ms - 3:
        raise ResearchError(
            "open_exec_offset_ms must leave room for intrabar probes before bar close"
        )

    if perp_stream.empty:
        raise ResearchError("Perp stream is empty; cannot build replay bundle")

    quality = map_record_quality(perp_stream.provenance.source_backend, term_basis=term_basis)
    prov_parts = [perp_stream.provenance.source_backend, perp_stream.source, mark_stream.source]
    if perp_stream.provenance.manifest_sha256:
        prov_parts.append(f"sha256:{perp_stream.provenance.manifest_sha256[:12]}")
    provenance_tag = "|".join(prov_parts)

    # Lean tuple-indexed lookup for mark bars (avoids dict-per-row memory blowup).
    mark_by_close: dict[int, tuple[Any, Any, Any, Any]] = {}
    mdf = mark_stream.data
    for cm, mo, mh, ml, mc in zip(
        mdf["close_ms"].tolist(),
        mdf["open"].tolist(),
        mdf["high"].tolist(),
        mdf["low"].tolist(),
        mdf["close"].tolist(),
        strict=True,
    ):
        mark_by_close[int(cm)] = (mo, mh, ml, mc)

    # Lean tuple-indexed lookup for spot bars (exact contemporaneous match, zero stale fill).
    spot_by_close: dict[int, tuple[int, Any, Any, Any, Any, Any, Any, bool]] = {}
    if spot_stream is not None:
        if spot_stream.instrument != perp_stream.instrument:
            raise ResearchError("Spot and perp streams must share the same instrument")
        if spot_stream.provenance.cutoff_ms > cutoff:
            raise ResearchError("Spot stream cutoff exceeds replay cutoff")
        sdf = spot_stream.data
        s_vol_col = sdf["volume"].tolist() if "volume" in sdf.columns else [0.0] * len(sdf)
        s_qvol_col = (
            sdf["quote_volume"].tolist() if "quote_volume" in sdf.columns else [0.0] * len(sdf)
        )
        s_gap_col = (
            sdf["quality_gap_before"].tolist()
            if "quality_gap_before" in sdf.columns
            else [False] * len(sdf)
        )
        for cm, av, so, sh, sl, sc, sv, sqv, sgap in zip(
            sdf["close_ms"].tolist(),
            sdf["available_ms"].tolist(),
            sdf["open"].tolist(),
            sdf["high"].tolist(),
            sdf["low"].tolist(),
            sdf["close"].tolist(),
            s_vol_col,
            s_qvol_col,
            s_gap_col,
            strict=True,
        ):
            spot_by_close[int(cm)] = (int(av), so, sh, sl, sc, sv, sqv, bool(sgap))

    # Optional causal alignment of extra streams (e.g. DATA-04 or lagged OI).
    extra_cols: list[str] = []
    extra_col_lists: dict[str, list[Any]] = {}
    if extra_streams:
        aligned = align_causal_streams(perp_stream, extra_streams)
        base_cols = set(perp_stream.data.columns)
        extra_cols = [c for c in aligned.data.columns if c not in base_cols]
        extra_col_lists = {c: aligned.data[c].tolist() for c in extra_cols}

    # Collect valid priced bars strictly before eval_end_ms / cutoff.
    priced_bars: list[tuple[Any, ...]] = []
    bar_budgets_by_index: dict[int, Decimal] = {}
    mark_gap_windows: list[tuple[int, int]] = []
    spot_missing_close_ms: list[int] = []
    prev_was_mark_gap = False
    prev_spot_missing = False
    prev_raw_cap: Decimal | None = None

    pdf = perp_stream.data
    n_perp = len(pdf)
    p_open_ms_l = pdf["open_ms"].tolist()
    p_close_ms_l = pdf["close_ms"].tolist()
    p_avail_ms_l = pdf["available_ms"].tolist()
    p_open_l = pdf["open"].tolist()
    p_high_l = pdf["high"].tolist()
    p_low_l = pdf["low"].tolist()
    p_close_l = pdf["close"].tolist()
    p_vol_l = pdf["volume"].tolist() if "volume" in pdf.columns else [0.0] * n_perp
    p_qvol_l = pdf["quote_volume"].tolist() if "quote_volume" in pdf.columns else [0.0] * n_perp
    p_warm_l = (
        pdf["quality_is_warmup"].tolist()
        if "quality_is_warmup" in pdf.columns
        else [False] * n_perp
    )
    p_gap_l = (
        pdf["quality_gap_before"].tolist()
        if "quality_gap_before" in pdf.columns
        else [False] * n_perp
    )

    empty_extras: Mapping[str, Any] = MappingProxyType({})
    window_hi = min(ev_e, cutoff)

    for idx in range(n_perp):
        open_ms = int(p_open_ms_l[idx])
        close_ms = int(p_close_ms_l[idx])
        if close_ms >= window_hi:
            continue
        eff_avail = max(int(p_avail_ms_l[idx]), close_ms + observation_lag_ms)
        if eff_avail >= cutoff:
            continue

        mtup = mark_by_close.get(close_ms)
        if mtup is None or not all(_is_valid_number(x) for x in mtup):
            if strict_mark_coverage:
                raise ResearchError(f"Missing contemporaneous mark bar at close_ms={close_ms}")
            mark_gap_windows.append((open_ms, close_ms))
            prev_was_mark_gap = True
            continue

        stup = spot_by_close.get(close_ms)
        spot_ok = (
            stup is not None
            and stup[0] <= eff_avail
            and all(_is_valid_number(x) for x in stup[1:5])
        )
        if spot_stream is not None and not spot_ok:
            spot_missing_close_ms.append(close_ms)

        # P1-01: Tradable perp prices validated against lifecycle base tick;
        # raw mark & spot prices preserved as exact Decimals WITHOUT tick coercion!
        p_open = _to_tradable_decimal_price(p_open_l[idx], terms.tick)
        p_high = _to_tradable_decimal_price(p_high_l[idx], terms.tick)
        p_low = _to_tradable_decimal_price(p_low_l[idx], terms.tick)
        p_close = _to_tradable_decimal_price(p_close_l[idx], terms.tick)

        m_open = _to_exact_positive_decimal(mtup[0])
        m_high = _to_exact_positive_decimal(mtup[1])
        m_low = _to_exact_positive_decimal(mtup[2])
        m_close = _to_exact_positive_decimal(mtup[3])

        p_vol = _to_exact_nonneg_decimal(p_vol_l[idx])
        p_qvol = _to_exact_nonneg_decimal(p_qvol_l[idx])

        # P1-03: Strictly causal shared per-bar liquidity budget:
        # for k > 0, use ONLY prior completed bar (k - 1) volume (100% known before bar k
        # opens, strictly invariant to bar k's final volume). Bar 0 has no prior completed
        # bar (budget = ZERO unless explicit synthetic capacity_override is provided).
        raw_cap = _extract_raw_bar_capacity(
            p_vol,
            lot=terms.lot,
            fraction=capacity_fraction,
            capacity_override=capacity_override,
        )
        if capacity_override is not None:
            bar_budget = raw_cap
        elif prev_raw_cap is None:
            bar_budget = ZERO
        else:
            bar_budget = prev_raw_cap
        prev_raw_cap = raw_cap

        s_open = s_high = s_low = s_close = s_vol = s_qvol = None
        if spot_ok and stup is not None:
            s_open = _to_exact_positive_decimal(stup[1])
            s_high = _to_exact_positive_decimal(stup[2])
            s_low = _to_exact_positive_decimal(stup[3])
            s_close = _to_exact_positive_decimal(stup[4])
            s_vol = _to_exact_nonneg_decimal(stup[5])
            s_qvol = _to_exact_nonneg_decimal(stup[6])

        if extra_cols:
            epay: dict[str, Any] = {}
            for col in extra_cols:
                v = extra_col_lists[col][idx]
                epay[col] = None if (v is None or pd.isna(v)) else v
            extras_map: Mapping[str, Any] = MappingProxyType(epay)
        else:
            extras_map = empty_extras

        bar_idx = len(priced_bars)
        bar_budgets_by_index[bar_idx] = bar_budget
        ctx = BarObservationContext(
            instrument=perp_stream.instrument,
            frame=perp_stream.frame,
            frame_ms=frame_ms,
            bar_index=bar_idx,
            open_ms=open_ms,
            close_ms=close_ms,
            available_ms=eff_avail,
            in_eval_window=eff_avail >= ev_s,
            is_warmup=bool(p_warm_l[idx]),
            gap_before=bool(p_gap_l[idx]) or prev_was_mark_gap,
            perp_open=p_open,
            perp_high=p_high,
            perp_low=p_low,
            perp_close=p_close,
            perp_volume=p_vol,
            perp_quote_volume=p_qvol,
            mark_open=m_open,
            mark_high=m_high,
            mark_low=m_low,
            mark_close=m_close,
            spot_available=spot_ok,
            spot_gap_before=(stup[7] if stup is not None else False) or prev_spot_missing,
            spot_open=s_open,
            spot_high=s_high,
            spot_low=s_low,
            spot_close=s_close,
            spot_volume=s_vol,
            spot_quote_volume=s_qvol,
            extras=extras_map,
        )
        priced_bars.append((bar_idx, open_ms, close_ms, eff_avail, bar_budget, ctx))
        prev_was_mark_gap = False
        prev_spot_missing = not spot_ok

    if len(priced_bars) < 2:
        raise ResearchError(
            "Need at least two priced bars inside the window to build a replay tape"
        )

    first_close_ms = priced_bars[0][2]
    last_close_ms = priced_bars[-1][2]
    unpriceable_funding: list[int] = []
    funding_events: list[tuple[int, Decimal]] = []
    if funding_stream is not None and not funding_stream.empty:
        if funding_stream.instrument != perp_stream.instrument:
            raise ResearchError("Funding and perp streams must share the same instrument")
        fdf = funding_stream.data
        for raw_ft, raw_rate in zip(
            fdf["funding_time_ms"].tolist(), fdf["funding_rate"].tolist(), strict=True
        ):
            ft = int(raw_ft)
            if ft >= cutoff or ft > last_close_ms:
                continue
            if ft < first_close_ms:
                unpriceable_funding.append(ft)
                continue
            funding_events.append((ft, _to_decimal_rate(raw_rate)))
        funding_events.sort(key=lambda item: item[0])

    known_seq = known_funding_sequences or {}
    # Each event: (ev_ms, prio, bar_idx, source, Observation, terminal, allow_decision)
    raw_events: list[tuple[int, int, int, str, Observation, bool, bool]] = []
    context_by_source: dict[str, BarObservationContext] = {}
    decision_sources: list[str] = []
    off_grid_collisions: list[int] = []
    scheduled_funding_times: list[int] = []

    bar_closes = [b[2] for b in priced_bars]
    f_idx = 0
    low_prio, high_prio = (3, 4) if intrabar_probe_order == "LOW_THEN_HIGH" else (4, 3)

    for k, (bar_idx, open_ms, close_ms, avail_ms, bar_budget, ctx) in enumerate(priced_bars):
        is_last = k == len(priced_bars) - 1
        bar_tag = f"{perp_stream.source}@{close_ms}"
        on_grid_close_rate: Decimal | None = None

        while f_idx < len(funding_events) and funding_events[f_idx][0] <= close_ms:
            ft, rate = funding_events[f_idx]
            f_idx += 1
            if ft == close_ms and on_grid_close_rate is None:
                scheduled_funding_times.append(ft)
                on_grid_close_rate = rate
                continue

            latest_mark = None
            for prev_k in range(k, -1, -1):
                if bar_closes[prev_k] <= ft:
                    latest_mark = priced_bars[prev_k][5].mark_close
                    break
            if latest_mark is None:
                unpriceable_funding.append(ft)
                continue

            scheduled_funding_times.append(ft)
            inside_bar = open_ms < ft < close_ms
            if inside_bar:
                seq = known_seq.get(ft, "UNKNOWN")
                if seq == "UNKNOWN":
                    off_grid_collisions.append(ft)
                src = f"{perp_stream.source}:funding@{ft}"
                raw_events.append(
                    (
                        ft,
                        5,
                        bar_idx,
                        src,
                        Observation(
                            mark=latest_mark,
                            trade=None,
                            capacity=bar_budget,
                            rate=rate,
                            sequence=seq,
                            allow_discretionary=False,
                            protective_low=ctx.perp_low,
                            protective_high=ctx.perp_high,
                        ),
                        False,
                        False,
                    )
                )
            else:
                src = f"{perp_stream.source}:funding@{ft}"
                raw_events.append(
                    (
                        ft,
                        1,
                        bar_idx,
                        src,
                        Observation(
                            mark=latest_mark,
                            trade=None,
                            capacity=ZERO,
                            rate=rate,
                            sequence=None,
                            allow_discretionary=False,
                        ),
                        False,
                        False,
                    )
                )

        probe_base_ms = open_ms + 1
        if k > 0 and bar_execution_mode == "NEXT_OPEN_OR_CLOSE":
            open_exec_ms = open_ms + open_exec_offset_ms
            raw_events.append(
                (
                    open_exec_ms,
                    2,
                    bar_idx,
                    f"{bar_tag}:open",
                    Observation(
                        mark=ctx.mark_open,
                        trade=ctx.perp_open,
                        capacity=bar_budget,
                        allow_discretionary=True,
                    ),
                    False,
                    False,
                )
            )
            probe_base_ms = open_exec_ms + 1

        if k > 0:
            has_low_exc = ctx.perp_low < min(ctx.perp_open, ctx.perp_close) or ctx.mark_low < min(
                ctx.mark_open, ctx.mark_close
            )
            has_high_exc = ctx.perp_high > max(
                ctx.perp_open, ctx.perp_close
            ) or ctx.mark_high > max(ctx.mark_open, ctx.mark_close)
            first_probe_ms = min(probe_base_ms, close_ms - 2)
            second_probe_ms = min(probe_base_ms + 1, close_ms - 1)
            low_ms = first_probe_ms if intrabar_probe_order == "LOW_THEN_HIGH" else second_probe_ms
            high_ms = second_probe_ms if intrabar_probe_order == "LOW_THEN_HIGH" else first_probe_ms
            if has_low_exc:
                raw_events.append(
                    (
                        low_ms,
                        low_prio,
                        bar_idx,
                        f"{bar_tag}:probe_low",
                        Observation(
                            mark=ctx.mark_low,
                            trade=None,
                            capacity=bar_budget,
                            allow_discretionary=False,
                            protective_low=ctx.perp_low,
                        ),
                        False,
                        False,
                    )
                )
            if has_high_exc:
                raw_events.append(
                    (
                        high_ms,
                        high_prio,
                        bar_idx,
                        f"{bar_tag}:probe_high",
                        Observation(
                            mark=ctx.mark_high,
                            trade=None,
                            capacity=bar_budget,
                            allow_discretionary=False,
                            protective_high=ctx.perp_high,
                        ),
                        False,
                        False,
                    )
                )

        close_seq = (
            known_seq.get(close_ms, "FUNDING_FIRST") if on_grid_close_rate is not None else None
        )
        if is_last:
            term_src = f"{bar_tag}:terminal"
            raw_events.append(
                (
                    close_ms,
                    9,
                    bar_idx,
                    term_src,
                    Observation(
                        mark=ctx.mark_close,
                        trade=ctx.perp_close,
                        capacity=bar_budget,
                        rate=on_grid_close_rate,
                        sequence=close_seq,
                        allow_discretionary=True,
                    ),
                    True,
                    False,
                )
            )
            context_by_source[term_src] = ctx
        else:
            close_src = f"{bar_tag}:close"
            inline_decision = avail_ms == close_ms
            raw_events.append(
                (
                    close_ms,
                    0,
                    bar_idx,
                    close_src,
                    Observation(
                        mark=ctx.mark_close,
                        trade=ctx.perp_close,
                        capacity=bar_budget,
                        rate=on_grid_close_rate,
                        sequence=close_seq,
                        allow_discretionary=True,
                    ),
                    False,
                    inline_decision,
                )
            )
            if inline_decision:
                context_by_source[close_src] = ctx
                decision_sources.append(close_src)
            elif avail_ms < last_close_ms:
                dec_src = f"{bar_tag}:decision"
                raw_events.append(
                    (
                        avail_ms,
                        6,
                        bar_idx,
                        dec_src,
                        Observation(
                            mark=ctx.mark_close,
                            trade=None,
                            capacity=ZERO,
                            allow_discretionary=False,
                        ),
                        False,
                        True,
                    )
                )
                context_by_source[dec_src] = ctx
                decision_sources.append(dec_src)

    raw_events.sort(key=lambda item: (item[0], item[1]))

    records: list[Record] = []
    source_to_bar_index: dict[str, int] = {}
    for ev_ms, _prio, bar_idx, src, obs, is_term, allow_dec in raw_events:
        source_to_bar_index[src] = bar_idx
        records.append(
            Record(
                instrument=perp_stream.instrument,
                source=src,
                time_ms=ev_ms,
                available_ms=ev_ms,
                value=obs,
                provenance=provenance_tag,
                start_ms=None,
                time_unit="ms",
                quality=quality,
                terminal=is_term,
                allow_decision=allow_dec,
            )
        )

    return BarReplayBundle(
        instrument=perp_stream.instrument,
        frame=perp_stream.frame,
        frame_ms=frame_ms,
        eval_start_ms=ev_s,
        eval_end_ms=ev_e,
        quality=quality,
        provenance_tag=provenance_tag,
        records=tuple(records),
        funding_times=tuple(sorted(scheduled_funding_times)),
        context_by_source=MappingProxyType(context_by_source),
        decision_sources=tuple(decision_sources),
        bar_budgets_by_index=MappingProxyType(bar_budgets_by_index),
        source_to_bar_index=MappingProxyType(source_to_bar_index),
        mark_gap_windows=tuple(mark_gap_windows),
        spot_missing_bar_close_ms=tuple(spot_missing_close_ms),
        unpriceable_funding_times=tuple(sorted(unpriceable_funding)),
        off_grid_funding_collision_times=tuple(sorted(off_grid_collisions)),
        bar_execution_mode=bar_execution_mode,
        capacity_budget_mode=capacity_budget_mode,
        intrabar_probe_order=intrabar_probe_order,
        observation_lag_ms=observation_lag_ms,
    )


@exact
def plan_target_transition(
    state: State,
    *,
    desired_coins: Decimal,
    desired_stop: Decimal | None,
    key_prefix: str,
) -> tuple[Intent | Cancel, ...]:
    """Safely transition live orders and positions toward ``desired_coins``.

    Enforces:
      1. Pending cancellation BEFORE opposite target changes or conflicting stops.
      2. Residual protection: any partial fill that raced a cancel retains its
         lifecycle stop and is flattened cleanly before opposite admission.
      3. Reversals are split at flat (never crossing zero in one Intent).
    """
    target = decimal(desired_coins)
    pending_orders = state.orders

    if target == 0:
        cancels = [
            Cancel(o.intent.key)
            for o in pending_orders
            if o.intent.stop is not None and o.cancel_ms is None
        ]
        if cancels:
            return tuple(cancels)
        if state.quantity != 0:
            pending_reduces = sum(o.remaining for o in pending_orders if o.intent.stop is None)
            unbooked = abs(state.quantity) - pending_reduces
            if unbooked > 0:
                delta = -unbooked if state.quantity > 0 else unbooked
                return (Intent(f"{key_prefix}:flat", delta, None),)
        return ()

    desired_side = 1 if target > 0 else -1
    conflicting = [
        o
        for o in pending_orders
        if o.side != desired_side
        or (
            o.intent.stop is not None and desired_stop is not None and o.intent.stop != desired_stop
        )
    ]
    if conflicting:
        to_cancel = [Cancel(o.intent.key) for o in conflicting if o.cancel_ms is None]
        return tuple(to_cancel)

    if state.quantity * desired_side < 0:
        pending_reduces = sum(o.remaining for o in pending_orders if o.intent.stop is None)
        unbooked = abs(state.quantity) - pending_reduces
        if unbooked > 0:
            delta = -unbooked if state.quantity > 0 else unbooked
            return (Intent(f"{key_prefix}:unwind", delta, None),)
        return ()

    net_intent = state.target(f"{key_prefix}:tgt", target, desired_stop)
    if net_intent is None:
        return ()
    if net_intent.delta * desired_side > 0:
        if desired_stop is None:
            raise ResearchError("Increasing target requires a protective stop")
        if state.stop is not None and state.stop != desired_stop:
            net_intent = Intent(net_intent.key, net_intent.delta, state.stop)
        return (net_intent,)
    return (Intent(net_intent.key, net_intent.delta, None),)


@dataclass(frozen=True, slots=True)
class OpportunityLogEntry:
    """Policy-emitted opportunity journal entry for common-state & displacement analysis."""

    episode_id: str
    study_id: str
    policy_id: str
    direction: int
    origin_time_ms: int
    decision_time_ms: int
    disposition: OpportunityDisposition
    entry_order_key: str | None = None
    planned_stop: Decimal | None = None
    notes: str = ""


@dataclass(frozen=True, slots=True)
class EpisodeOutcome:
    """Reconciled economic outcome for one originating opportunity / lifecycle episode."""

    episode_id: str
    study_id: str
    policy_id: str
    direction: int
    origin_time_ms: int
    decision_time_ms: int
    entry_time_ms: int | None
    exit_time_ms: int | None
    disposition: OpportunityDisposition
    r0_planned: Decimal
    r_filled: Decimal
    r_peak: Decimal
    gross_price_pnl: Decimal
    spread_proxy_cost: Decimal
    slippage_cost: Decimal
    forced_gap_cost: Decimal
    fee_cost: Decimal
    funding_pnl: Decimal
    net_pnl: Decimal
    net_r_on_planned: Decimal
    holding_time_ms: int
    capital_time_usdt_ms: Decimal
    terminal_closed: bool
    forced_liquidated: bool


@dataclass(frozen=True, slots=True)
class BarCapacityAudit:
    """Unified all-phase per-bar single-use liquidity audit across the entire replay."""

    capacity_budget_mode: CapacityBudgetMode
    bars_with_fills: int
    bars_at_capacity_limit: int
    max_bar_budget_utilization: Decimal
    forced_overflow_bars: int
    forced_overflow_excess_coins: Decimal
    terminal_overflow_bars: int
    terminal_overflow_excess_coins: Decimal
    capacity_overdraw_violations: int
    capacity_overflow_unresolved: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "capacity_budget_mode": self.capacity_budget_mode,
            "bars_with_fills": self.bars_with_fills,
            "bars_at_capacity_limit": self.bars_at_capacity_limit,
            "max_bar_budget_utilization": str(self.max_bar_budget_utilization),
            "forced_overflow_bars": self.forced_overflow_bars,
            "forced_overflow_excess_coins": str(self.forced_overflow_excess_coins),
            "terminal_overflow_bars": self.terminal_overflow_bars,
            "terminal_overflow_excess_coins": str(self.terminal_overflow_excess_coins),
            "capacity_overdraw_violations": self.capacity_overdraw_violations,
            "capacity_overflow_unresolved": self.capacity_overflow_unresolved,
        }


@dataclass(frozen=True, slots=True)
class AccountMetrics:
    """Complete independent account evaluation over a common chronological calendar."""

    study_id: str
    policy_id: str
    instrument: str
    calendar_start_ms: int
    calendar_end_ms: int
    scenario: Scenario
    cost_scenario: str
    latency_activation_ms: int
    intrabar_probe_order: IntrabarProbeOrder
    quality_labels_seen: tuple[str, ...]
    risk_basis_definition: str
    initial_cash: Decimal
    final_nav: Decimal
    total_net_pnl: Decimal
    compounded_return: Decimal
    arithmetic_mean_daily_return: Decimal
    compounded_from_daily: Decimal
    total_days: int
    flat_days: int
    active_days: int
    max_drawdown: Decimal
    max_intraday_drawdown: Decimal
    worst_daily_return: Decimal
    gross_price_pnl: Decimal
    spread_proxy_cost: Decimal
    slippage_cost: Decimal
    forced_gap_cost: Decimal
    fee_cost: Decimal
    funding_pnl: Decimal
    accounting_conservation_error: Decimal
    total_planned_risk: Decimal
    total_filled_risk: Decimal
    max_peak_risk: Decimal
    occupied_time_fraction: Decimal
    avg_marked_exposure_fraction: Decimal
    capital_time_usdt_days: Decimal
    return_on_capital_time: Decimal
    originating_opportunities: int
    filled_episodes: int
    nonfill_opportunities: int
    displaced_opportunities: int
    forced_liquidations: int
    insolvent: bool
    terminal_flattened: bool
    mark_gap_exposure_unresolved: bool
    capacity_overflow_unresolved: bool
    capacity_audit: BarCapacityAudit
    daily_returns: tuple[tuple[int, Decimal], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id,
            "policy_id": self.policy_id,
            "instrument": self.instrument,
            "calendar_start_ms": self.calendar_start_ms,
            "calendar_end_ms": self.calendar_end_ms,
            "scenario": self.scenario,
            "cost_scenario": self.cost_scenario,
            "latency_activation_ms": self.latency_activation_ms,
            "intrabar_probe_order": self.intrabar_probe_order,
            "quality_labels_seen": list(self.quality_labels_seen),
            "risk_basis_definition": self.risk_basis_definition,
            "initial_cash": str(self.initial_cash),
            "final_nav": str(self.final_nav),
            "total_net_pnl": str(self.total_net_pnl),
            "compounded_return": str(self.compounded_return),
            "arithmetic_mean_daily_return": str(self.arithmetic_mean_daily_return),
            "compounded_from_daily": str(self.compounded_from_daily),
            "total_days": self.total_days,
            "flat_days": self.flat_days,
            "active_days": self.active_days,
            "max_drawdown": str(self.max_drawdown),
            "max_intraday_drawdown": str(self.max_intraday_drawdown),
            "worst_daily_return": str(self.worst_daily_return),
            "gross_price_pnl": str(self.gross_price_pnl),
            "spread_proxy_cost": str(self.spread_proxy_cost),
            "slippage_cost": str(self.slippage_cost),
            "forced_gap_cost": str(self.forced_gap_cost),
            "fee_cost": str(self.fee_cost),
            "funding_pnl": str(self.funding_pnl),
            "accounting_conservation_error": str(self.accounting_conservation_error),
            "total_planned_risk": str(self.total_planned_risk),
            "total_filled_risk": str(self.total_filled_risk),
            "max_peak_risk": str(self.max_peak_risk),
            "occupied_time_fraction": str(self.occupied_time_fraction),
            "avg_marked_exposure_fraction": str(self.avg_marked_exposure_fraction),
            "capital_time_usdt_days": str(self.capital_time_usdt_days),
            "return_on_capital_time": str(self.return_on_capital_time),
            "originating_opportunities": self.originating_opportunities,
            "filled_episodes": self.filled_episodes,
            "nonfill_opportunities": self.nonfill_opportunities,
            "displaced_opportunities": self.displaced_opportunities,
            "forced_liquidations": self.forced_liquidations,
            "insolvent": self.insolvent,
            "terminal_flattened": self.terminal_flattened,
            "mark_gap_exposure_unresolved": self.mark_gap_exposure_unresolved,
            "capacity_overflow_unresolved": self.capacity_overflow_unresolved,
            "capacity_audit": self.capacity_audit.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class ReplayEvaluation:
    """Combined exact lifecycle trace, episode ledger, and account metrics."""

    steps: tuple[Step, ...]
    episodes: tuple[EpisodeOutcome, ...]
    account: AccountMetrics


@dataclass(frozen=True, slots=True)
class CommonStateComparison:
    """Conditional/common-state comparison paired by originating ``episode_id``."""

    study_id: str
    candidate_id: str
    control_id: str
    scenario: Scenario
    cost_scenario: str
    total_originating_opportunities: int
    both_filled: int
    candidate_only_filled: int
    control_only_filled: int
    neither_filled: int
    candidate_displaced_count: int
    control_displaced_count: int
    candidate_nonfill_count: int
    control_nonfill_count: int
    candidate_net_r_per_originating_opp: Decimal
    control_net_r_per_originating_opp: Decimal
    paired_delta_r_per_originating_opp: Decimal
    candidate_net_r_per_filled_trade: Decimal
    control_net_r_per_filled_trade: Decimal
    missed_entry_control_pnl_usdt: Decimal
    missed_entry_control_r: Decimal
    candidate_disposition_counts: Mapping[str, int]
    control_disposition_counts: Mapping[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id,
            "candidate_id": self.candidate_id,
            "control_id": self.control_id,
            "scenario": self.scenario,
            "cost_scenario": self.cost_scenario,
            "total_originating_opportunities": self.total_originating_opportunities,
            "both_filled": self.both_filled,
            "candidate_only_filled": self.candidate_only_filled,
            "control_only_filled": self.control_only_filled,
            "neither_filled": self.neither_filled,
            "candidate_displaced_count": self.candidate_displaced_count,
            "control_displaced_count": self.control_displaced_count,
            "candidate_nonfill_count": self.candidate_nonfill_count,
            "control_nonfill_count": self.control_nonfill_count,
            "candidate_net_r_per_originating_opp": str(self.candidate_net_r_per_originating_opp),
            "control_net_r_per_originating_opp": str(self.control_net_r_per_originating_opp),
            "paired_delta_r_per_originating_opp": str(self.paired_delta_r_per_originating_opp),
            "candidate_net_r_per_filled_trade": str(self.candidate_net_r_per_filled_trade),
            "control_net_r_per_filled_trade": str(self.control_net_r_per_filled_trade),
            "missed_entry_control_pnl_usdt": str(self.missed_entry_control_pnl_usdt),
            "missed_entry_control_r": str(self.missed_entry_control_r),
            "candidate_disposition_counts": dict(self.candidate_disposition_counts),
            "control_disposition_counts": dict(self.control_disposition_counts),
        }


@dataclass(frozen=True, slots=True)
class StudyComparisonReport:
    """Dual-view comparison (common-state + complete account) for one scenario."""

    study_id: str
    candidate: ReplayEvaluation
    control: ReplayEvaluation
    cash_account: AccountMetrics
    common_state: CommonStateComparison
    account_delta_net_pnl: Decimal
    account_delta_compounded_return: Decimal
    passive_buy_hold_account: AccountMetrics | None = None
    passive_price_only_reference_return: Decimal | None = None
    passive_episodes: tuple[EpisodeOutcome, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id,
            "candidate_account": self.candidate.account.as_dict(),
            "control_account": self.control.account.as_dict(),
            "cash_account": self.cash_account.as_dict(),
            "common_state": self.common_state.as_dict(),
            "account_delta_net_pnl": str(self.account_delta_net_pnl),
            "account_delta_compounded_return": str(self.account_delta_compounded_return),
            "passive_buy_hold_account": (
                self.passive_buy_hold_account.as_dict()
                if self.passive_buy_hold_account is not None
                else None
            ),
            "passive_price_only_reference_return": (
                str(self.passive_price_only_reference_return)
                if self.passive_price_only_reference_return is not None
                else None
            ),
        }


@exact
def verify_conservation(steps: Sequence[Step], initial_cash: Decimal) -> Decimal:
    """Independent S1 accounting parity & exact Decimal conservation check."""
    balance = decimal(initial_cash)
    qty = ZERO
    for step in steps:
        for post in step.postings:
            if post.delta:
                balance -= post.delta * post.price + post.fee
                qty += post.delta
            if post.rate is not None:
                expected_funding = -qty * post.mark.price * post.rate
                if post.funding != expected_funding:
                    raise ResearchError(
                        f"Funding mismatch at {post.time_ms}: {post.funding} != {expected_funding}"
                    )
                balance += post.funding
            expected_nav = balance + qty * post.mark.price
            if (post.cash, post.quantity, post.nav) != (balance, qty, expected_nav):
                raise ResearchError(f"Posting conservation mismatch at {post.source}")
        state = step.state
        expected_state_nav = balance + qty * step.record.value.mark
        if (state.cash, state.quantity, state.nav) != (balance, qty, expected_state_nav):
            raise ResearchError(f"State conservation mismatch at {step.record.source}")
        if state.protected != abs(qty):
            raise ResearchError(f"Unprotected exposure at {step.record.source}")
    if qty != 0 and not (steps and steps[-1].state.insolvent):
        raise ResearchError("Replay ended with non-zero residual quantity without insolvency")
    return ZERO


@exact
def verify_per_bar_capacity_conservation(
    bundle: BarReplayBundle, steps: Sequence[Step]
) -> BarCapacityAudit:
    """Verify single-use per-bar liquidity budget conservation across ALL fill phases (P1-03).

    Audits ``total_used = ord_used + forced_used + terminal_used`` against ``bar_budget``:
      - Raises ``ResearchError`` if ordinary/protective fills (``OPEN``, ``EXIT``, ``PROTECTIVE``)
        exceed ``bar_budget``.
      - Any ``FORCED`` or ``TERMINAL`` fill causing ``total_used > bar_budget`` is explicitly
        counted in ``capacity_overdraw_violations`` (never reported as 0 violations), records
        exact excess coins, and sets ``capacity_overflow_unresolved=True``.
    """
    ordinary_used_by_bar: dict[int, Decimal] = {}
    forced_by_bar: dict[int, Decimal] = {}
    terminal_by_bar: dict[int, Decimal] = {}

    for step in steps:
        bar_idx = bundle.source_to_bar_index.get(step.record.source)
        if bar_idx is None:
            continue
        for post in step.postings:
            if not post.delta:
                continue
            amt = abs(post.delta)
            if post.phase in ("OPEN", "EXIT", "PROTECTIVE"):
                ordinary_used_by_bar[bar_idx] = ordinary_used_by_bar.get(bar_idx, ZERO) + amt
            elif post.phase == "FORCED":
                forced_by_bar[bar_idx] = forced_by_bar.get(bar_idx, ZERO) + amt
            elif post.phase == "TERMINAL":
                terminal_by_bar[bar_idx] = terminal_by_bar.get(bar_idx, ZERO) + amt

    bars_with_fills = 0
    bars_at_limit = 0
    max_util = ZERO
    violations = 0
    forced_overflow_bars = 0
    forced_overflow_excess = ZERO
    terminal_overflow_bars = 0
    terminal_overflow_excess = ZERO

    touched_bars = set(ordinary_used_by_bar) | set(forced_by_bar) | set(terminal_by_bar)
    for bar_idx in touched_bars:
        budget = bundle.bar_budgets_by_index.get(bar_idx, ZERO)
        ord_used = ordinary_used_by_bar.get(bar_idx, ZERO)
        f_used = forced_by_bar.get(bar_idx, ZERO)
        t_used = terminal_by_bar.get(bar_idx, ZERO)
        total_used = ord_used + f_used + t_used
        if total_used > 0:
            bars_with_fills += 1
        if ord_used > budget:
            raise ResearchError(
                f"Per-bar liquidity budget overdrawn on bar {bar_idx}: "
                f"ordinary used {ord_used} > budget {budget}"
            )
        if budget > 0 and total_used > 0:
            util = total_used / budget
            max_util = max(max_util, util)
            if total_used >= budget:
                bars_at_limit += 1
        if total_used > budget:
            violations += 1
            rem_after_ord = max(ZERO, budget - ord_used)
            if f_used > 0:
                f_excess = max(ZERO, f_used - rem_after_ord)
                if f_excess > 0:
                    forced_overflow_bars += 1
                    forced_overflow_excess += f_excess
            rem_after_forced = max(ZERO, rem_after_ord - f_used)
            if t_used > 0:
                t_excess = max(ZERO, t_used - rem_after_forced)
                if t_excess > 0:
                    terminal_overflow_bars += 1
                    terminal_overflow_excess += t_excess

    overflow_unresolved = forced_overflow_bars > 0 or terminal_overflow_bars > 0
    return BarCapacityAudit(
        capacity_budget_mode=bundle.capacity_budget_mode,
        bars_with_fills=bars_with_fills,
        bars_at_capacity_limit=bars_at_limit,
        max_bar_budget_utilization=max_util,
        forced_overflow_bars=forced_overflow_bars,
        forced_overflow_excess_coins=forced_overflow_excess,
        terminal_overflow_bars=terminal_overflow_bars,
        terminal_overflow_excess_coins=terminal_overflow_excess,
        capacity_overdraw_violations=violations,
        capacity_overflow_unresolved=overflow_unresolved,
    )


@exact
def _decompose_posting_costs(
    postings: Sequence[Posting], cost_spec: ExecutionCostSpec
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (gross_price_pnl, spread_cost, slippage_cost, forced_gap_cost, fee_cost, funding_pnl)."""
    gross_cash_delta = ZERO
    spread_cost = ZERO
    slippage_cost = ZERO
    forced_gap_cost = ZERO
    fee_cost = ZERO
    funding_pnl = ZERO

    impact_bps = cost_spec.total_impact_bps
    spread_share = (cost_spec.half_spread_bps / impact_bps) if impact_bps > 0 else ZERO

    for post in postings:
        if post.delta:
            ref = post.reference
            if ref is None or post.price is None:
                raise ResearchError("Fill posting missing reference or execution price")
            gross_cash_delta -= post.delta * ref
            price_slip_total = post.delta * (post.price - ref)
            if post.phase == "FORCED":
                total_forced_bps = impact_bps + cost_spec.forced_gap_bps
                if total_forced_bps > 0:
                    gap_part = price_slip_total * (cost_spec.forced_gap_bps / total_forced_bps)
                    ord_part = price_slip_total - gap_part
                else:
                    gap_part = ZERO
                    ord_part = price_slip_total
                forced_gap_cost += gap_part
                s_part = ord_part * spread_share
                spread_cost += s_part
                slippage_cost += ord_part - s_part
            else:
                s_part = price_slip_total * spread_share
                spread_cost += s_part
                slippage_cost += price_slip_total - s_part
            fee_cost += post.fee
        if post.rate is not None:
            funding_pnl += post.funding

    return gross_cash_delta, spread_cost, slippage_cost, forced_gap_cost, fee_cost, funding_pnl


@exact
def _compute_daily_metrics(
    steps: Sequence[Step],
    *,
    initial_cash: Decimal,
    eval_start_ms: int,
    eval_end_ms: int,
) -> tuple[
    tuple[tuple[int, Decimal], ...],
    Decimal,
    Decimal,
    int,
    int,
    Decimal,
    Decimal,
    Decimal,
]:
    """Compute UTC daily returns preserving flat days, compounded check, and drawdowns."""
    first_day = (eval_start_ms // DAY) * DAY
    last_day = ((eval_end_ms - 1) // DAY) * DAY
    days: list[int] = []
    d_cursor = first_day
    while d_cursor <= last_day:
        days.append(d_cursor)
        d_cursor += DAY

    intraday_peak = decimal(initial_cash)
    max_intraday_dd = ZERO
    nav_by_day: dict[int, Decimal] = {}
    active_day_set: set[int] = set()

    cur_nav = decimal(initial_cash)
    for step in steps:
        t_ms = step.record.time_ms
        cur_nav = step.state.nav
        if t_ms >= eval_start_ms:
            intraday_peak = max(intraday_peak, cur_nav)
            if intraday_peak > 0:
                dd = (intraday_peak - cur_nav) / intraday_peak
                max_intraday_dd = max(max_intraday_dd, dd)
            day_key = (t_ms // DAY) * DAY
            nav_by_day[day_key] = cur_nav
            if (
                step.state.quantity != 0
                or step.state.orders
                or any(
                    p.delta != 0 or (p.rate is not None and p.funding != 0) for p in step.postings
                )
            ):
                active_day_set.add(day_key)

    daily_returns: list[tuple[int, Decimal]] = []
    prev_nav = decimal(initial_cash)
    daily_peak = decimal(initial_cash)
    max_dd = ZERO
    compounded = D(1)
    worst_ret = ZERO
    flat_days = 0
    active_days = 0

    for day_key in days:
        end_nav = nav_by_day.get(day_key, prev_nav)
        ret = (end_nav - prev_nav) / prev_nav if prev_nav > 0 else ZERO
        daily_returns.append((day_key, ret))
        compounded *= D(1) + ret
        worst_ret = min(worst_ret, ret)
        daily_peak = max(daily_peak, end_nav)
        if daily_peak > 0:
            dd = (daily_peak - end_nav) / daily_peak
            max_dd = max(max_dd, dd)
        if day_key in active_day_set:
            active_days += 1
        else:
            flat_days += 1
        prev_nav = end_nav

    mean_daily = (
        sum((r for _, r in daily_returns), ZERO) / D(len(daily_returns)) if daily_returns else ZERO
    )
    return (
        tuple(daily_returns),
        mean_daily,
        compounded - D(1),
        flat_days,
        active_days,
        max_dd,
        max_intraday_dd,
        worst_ret,
    )


@exact
def _reconcile_episodes(
    steps: Sequence[Step],
    opportunities: Sequence[OpportunityLogEntry],
    cost_spec: ExecutionCostSpec,
) -> tuple[EpisodeOutcome, ...]:
    """Reconcile policy-logged opportunities with exact lifecycle fills, costs and risk."""
    opp_by_key: dict[str, OpportunityLogEntry] = {}
    for opp in opportunities:
        if opp.entry_order_key is not None:
            opp_by_key[opp.entry_order_key] = opp

    filled_by_ep_id: dict[str, EpisodeOutcome] = {}
    active_opp: OpportunityLogEntry | None = None
    ep_postings: list[Posting] = []
    ep_entry_ms: int | None = None
    ep_r0 = ZERO
    ep_r_filled = ZERO
    ep_r_peak = ZERO
    ep_cap_time = ZERO
    ep_terminal = False
    ep_forced = False
    prev_step_ms: int | None = None
    prev_qty = ZERO
    prev_cap = ZERO

    for step in steps:
        t_ms = step.record.time_ms
        if prev_step_ms is not None and active_opp is not None:
            dt = max(0, t_ms - prev_step_ms)
            ep_cap_time += prev_cap * D(dt)

        for post in step.postings:
            if post.phase == "OPEN" and active_opp is None:
                parts = post.source.split(":OPEN:", 1)
                order_key = parts[1] if len(parts) == 2 else ""
                active_opp = opp_by_key.get(order_key)
                if active_opp is None:
                    active_opp = OpportunityLogEntry(
                        episode_id=order_key or post.source,
                        study_id="UNKNOWN",
                        policy_id="UNKNOWN",
                        direction=1 if post.delta > 0 else -1,
                        origin_time_ms=post.time_ms,
                        decision_time_ms=post.time_ms,
                        disposition="FILLED",
                        entry_order_key=order_key,
                    )
                ep_entry_ms = post.time_ms
                ep_postings = []
                ep_r0 = ZERO
                ep_r_filled = ZERO
                ep_r_peak = ZERO
                ep_cap_time = ZERO
                ep_terminal = False
                ep_forced = False

            if active_opp is not None:
                if post.delta != 0 or post.rate is not None:
                    ep_postings.append(post)
                if post.phase == "TERMINAL":
                    ep_terminal = True
                if post.phase == "FORCED":
                    ep_forced = True
                if post.delta != 0 and post.quantity == 0:
                    gross, spread_c, slip_c, gap_c, fee_c, fund_p = _decompose_posting_costs(
                        ep_postings, cost_spec
                    )
                    net_pnl = gross - spread_c - slip_c - gap_c - fee_c + fund_p
                    r0 = ep_r0 if ep_r0 > 0 else step.state.planned
                    r_filled = max(ep_r_filled, step.state.filled)
                    r_peak = max(ep_r_peak, step.state.peak)
                    net_r = (net_pnl / r0) if r0 > 0 else ZERO
                    filled_by_ep_id[active_opp.episode_id] = EpisodeOutcome(
                        episode_id=active_opp.episode_id,
                        study_id=active_opp.study_id,
                        policy_id=active_opp.policy_id,
                        direction=active_opp.direction,
                        origin_time_ms=active_opp.origin_time_ms,
                        decision_time_ms=active_opp.decision_time_ms,
                        entry_time_ms=ep_entry_ms,
                        exit_time_ms=post.time_ms,
                        disposition="FILLED",
                        r0_planned=r0,
                        r_filled=r_filled,
                        r_peak=r_peak,
                        gross_price_pnl=gross,
                        spread_proxy_cost=spread_c,
                        slippage_cost=slip_c,
                        forced_gap_cost=gap_c,
                        fee_cost=fee_c,
                        funding_pnl=fund_p,
                        net_pnl=net_pnl,
                        net_r_on_planned=net_r,
                        holding_time_ms=(
                            post.time_ms - ep_entry_ms if ep_entry_ms is not None else 0
                        ),
                        capital_time_usdt_ms=ep_cap_time,
                        terminal_closed=ep_terminal,
                        forced_liquidated=ep_forced,
                    )
                    active_opp = None
                    ep_postings = []
                    ep_entry_ms = None

        if active_opp is not None:
            if ep_r0 == 0 and step.state.planned > 0:
                ep_r0 = step.state.planned
            ep_r_filled = max(ep_r_filled, step.state.filled)
            ep_r_peak = max(ep_r_peak, step.state.peak)

        for fin in step.finished:
            if fin.filled == 0 and fin.intent.key in opp_by_key:
                opp = opp_by_key[fin.intent.key]
                if opp.episode_id not in filled_by_ep_id:
                    disp: OpportunityDisposition = (
                        "REJECTED_MARGIN"
                        if fin.status == "REJECTED"
                        else "CANCELLED_PENDING"
                        if fin.status == "CANCELLED"
                        else "EXPIRED_UNFILLED"
                    )
                    filled_by_ep_id[opp.episode_id] = EpisodeOutcome(
                        episode_id=opp.episode_id,
                        study_id=opp.study_id,
                        policy_id=opp.policy_id,
                        direction=opp.direction,
                        origin_time_ms=opp.origin_time_ms,
                        decision_time_ms=opp.decision_time_ms,
                        entry_time_ms=None,
                        exit_time_ms=None,
                        disposition=disp,
                        r0_planned=ZERO,
                        r_filled=ZERO,
                        r_peak=ZERO,
                        gross_price_pnl=ZERO,
                        spread_proxy_cost=ZERO,
                        slippage_cost=ZERO,
                        forced_gap_cost=ZERO,
                        fee_cost=ZERO,
                        funding_pnl=ZERO,
                        net_pnl=ZERO,
                        net_r_on_planned=ZERO,
                        holding_time_ms=0,
                        capital_time_usdt_ms=ZERO,
                        terminal_closed=False,
                        forced_liquidated=False,
                    )

        prev_step_ms = t_ms
        prev_qty = step.state.quantity
        prev_cap = (
            step.state.margin + step.state.reserved
            if (prev_qty != 0 or step.state.orders)
            else ZERO
        )

    outcomes: list[EpisodeOutcome] = []
    seen_ids: set[str] = set()
    for opp in opportunities:
        if opp.episode_id in seen_ids:
            continue
        seen_ids.add(opp.episode_id)
        if opp.episode_id in filled_by_ep_id:
            outcomes.append(filled_by_ep_id[opp.episode_id])
        else:
            disp_out: OpportunityDisposition = (
                "EXPIRED_UNFILLED" if opp.disposition == "FILLED" else opp.disposition
            )
            outcomes.append(
                EpisodeOutcome(
                    episode_id=opp.episode_id,
                    study_id=opp.study_id,
                    policy_id=opp.policy_id,
                    direction=opp.direction,
                    origin_time_ms=opp.origin_time_ms,
                    decision_time_ms=opp.decision_time_ms,
                    entry_time_ms=None,
                    exit_time_ms=None,
                    disposition=disp_out,
                    r0_planned=ZERO,
                    r_filled=ZERO,
                    r_peak=ZERO,
                    gross_price_pnl=ZERO,
                    spread_proxy_cost=ZERO,
                    slippage_cost=ZERO,
                    forced_gap_cost=ZERO,
                    fee_cost=ZERO,
                    funding_pnl=ZERO,
                    net_pnl=ZERO,
                    net_r_on_planned=ZERO,
                    holding_time_ms=0,
                    capital_time_usdt_ms=ZERO,
                    terminal_closed=False,
                    forced_liquidated=False,
                )
            )
    for ep_id, ep in filled_by_ep_id.items():
        if ep_id not in seen_ids:
            outcomes.append(ep)
    return tuple(outcomes)


@exact
def _run_shared_budget_replay(
    bundle: BarReplayBundle,
    user_policy: Callable[[Record, State], Any],
    *,
    initial_cash: Decimal,
    terms: Terms,
    execution: Execution,
    scenario: Scenario,
) -> tuple[Step, ...]:
    """Execute ``lifecycle.replay`` enforcing single-use per-bar liquidity conservation (P1-03).

    Uses a lazy record generator paired with a non-intrusive state observer so ``lifecycle.py``
    stays completely unmodified while guaranteeing that total ordinary + protective fills across
    all sub-bar records of bar ``k`` never exceed ``bundle.bar_budgets_by_index[k]``.
    """
    decision_source_set = frozenset(bundle.decision_sources)
    state_box: dict[str, Any] = {
        "bar_idx": -1,
        "remaining": ZERO,
        "prev_wanted_cb": False,
        "cb_seen": False,
        "prev_eff_cap": ZERO,
        "prev_has_long_px": False,
        "prev_has_short_px": False,
        "prev_qty": ZERO,
        "prev_filled": ZERO,
        "prev_stop": None,
        "prev_open_side": 0,
    }

    def record_stream() -> Iterator[Record]:
        for raw_row in bundle.records:
            bar_idx = bundle.source_to_bar_index[raw_row.source]
            if state_box["prev_wanted_cb"] and not state_box["cb_seen"]:
                # Callback was skipped on a non-terminal, solvent sub-bar record only when
                # lifecycle.py left self.triggered=True after protect() ran (consuming up to
                # prev_eff_cap if that record exposed a protective price for prev_qty's side).
                pq = state_box["prev_qty"]
                side_had_px = (pq > 0 and state_box["prev_has_long_px"]) or (
                    pq < 0 and state_box["prev_has_short_px"]
                )
                cap_used = min(abs(pq), state_box["prev_eff_cap"]) if side_had_px else ZERO
                if cap_used > 0:
                    state_box["prev_qty"] = pq - cap_used if pq > 0 else pq + cap_used
                    if bar_idx == state_box["bar_idx"]:
                        state_box["remaining"] = max(ZERO, state_box["remaining"] - cap_used)

            if bar_idx != state_box["bar_idx"]:
                state_box["bar_idx"] = bar_idx
                state_box["remaining"] = bundle.bar_budgets_by_index[bar_idx]

            rem = state_box["remaining"]
            orig_cap = raw_row.value.capacity
            eff_cap = min(orig_cap, rem) if orig_cap > 0 else ZERO
            obs = replace(raw_row.value, capacity=eff_cap) if eff_cap != orig_cap else raw_row.value
            # Observe every non-terminal sub-bar record so any OPEN, EXIT, PROTECTIVE,
            # or FORCED fill immediately decrements remaining bar budget (clamped at ZERO).
            wants_cb = not raw_row.terminal
            state_box["prev_wanted_cb"] = wants_cb
            state_box["cb_seen"] = False
            state_box["prev_eff_cap"] = eff_cap
            state_box["prev_has_long_px"] = obs.protective_low is not None or obs.trade is not None
            state_box["prev_has_short_px"] = (
                obs.protective_high is not None or obs.trade is not None
            )
            if obs is raw_row.value and raw_row.allow_decision == wants_cb:
                yield raw_row
            else:
                yield replace(raw_row, value=obs, allow_decision=wants_cb)

    @exact
    def budget_observer_policy(row: Record, state: State) -> tuple[Intent | Cancel, ...]:
        state_box["cb_seen"] = True
        prev_qty: Decimal = state_box["prev_qty"]
        prev_filled: Decimal = state_box["prev_filled"]
        prev_stop: Decimal | None = state_box["prev_stop"]
        prev_open_side: int = state_box["prev_open_side"]

        dq = state.quantity - prev_qty
        d_filled = state.filled - prev_filled

        if d_filled > 0 and row.value.trade is not None and row.value.allow_discretionary:
            open_side = (
                1
                if state.quantity > 0
                else -1
                if state.quantity < 0
                else prev_open_side
                if prev_open_side != 0
                else (1 if dq > 0 else -1)
            )
            stop_ref = state.stop if state.stop is not None else prev_stop
            if stop_ref is not None:
                exec_px, _ = execution.quote(row.value.trade, open_side)
                dist = abs(exec_px - stop_ref)
                q_open = (d_filled / dist) if dist > 0 else abs(dq)
                # Quantize to nearest exact lot to remove any 40th-digit division rounding.
                q_open = (q_open / terms.lot).to_integral_value() * terms.lot
                q_exit = max(ZERO, q_open - open_side * dq)
                consumed = q_open + q_exit
            else:
                consumed = abs(dq)
        else:
            consumed = abs(dq)

        if consumed > 0:
            state_box["remaining"] = max(ZERO, state_box["remaining"] - consumed)

        actions: tuple[Intent | Cancel, ...] = ()
        if row.source in decision_source_set:
            raw_actions = user_policy(row, state)
            actions = tuple(raw_actions) if raw_actions else ()

        # Track post-action risk basis reset (mirrors lifecycle._Account.submit lines 285-288).
        next_filled = state.filled
        next_stop = state.stop
        next_side = (
            1
            if state.quantity > 0
            else -1
            if state.quantity < 0
            else next((o.side for o in state.orders if o.intent.stop is not None), prev_open_side)
        )
        if state.quantity == 0 and not state.orders:
            for act in actions:
                if isinstance(act, Intent) and act.stop is not None:
                    next_filled = ZERO
                    next_stop = act.stop
                    next_side = 1 if act.delta > 0 else -1
                    break

        state_box["prev_qty"] = state.quantity
        state_box["prev_filled"] = next_filled
        state_box["prev_stop"] = next_stop
        state_box["prev_open_side"] = next_side
        return actions

    return replay(
        record_stream(),
        budget_observer_policy,
        cash=initial_cash,
        terms=terms,
        execution=execution,
        funding_times=bundle.funding_times,
        scenario=scenario,
    )


def make_passive_buy_hold_policy(
    *,
    study_id: str,
    policy_id: str,
    terms: Terms,
    cost_spec: ExecutionCostSpec,
    schedule: InstrumentFilterSchedule | None = None,
) -> Callable[
    [BarReplayBundle],
    tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]],
]:
    """Executable 1.0x unlevered perpetual buy-and-hold account comparator (ADV-02).

    Enters 1.0x long at the first evaluation bar and holds through all historical funding
    settlements until terminal flatten before cutoff, paying the exact same taker fee,
    spread proxy, slippage, and terminal costs as Candidate and Control.
    """
    execution = cost_spec.to_lifecycle_execution()

    def factory(
        bundle: BarReplayBundle,
    ) -> tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]]:
        opp_log: list[OpportunityLogEntry] = []
        entered = False

        @exact
        def policy(row: Record, state: State) -> tuple[Intent | Cancel, ...]:
            nonlocal entered
            if entered:
                return ()
            ctx = bundle.context_by_source.get(row.source)
            if ctx is None or not ctx.in_eval_window or ctx.is_warmup:
                return ()
            entered = True
            # Compute max affordable 1.0x unlevered lot size leaving room for entry impact + fee.
            quote_px, fee_per_coin = execution.quote(ctx.perp_close, 1)
            eff_cost_per_coin = quote_px + fee_per_coin
            raw_qty = (state.nav / eff_cost_per_coin) if eff_cost_per_coin > 0 else ZERO
            # Protective floor at 1 effective tick (>0); unlevered 1x position cannot breach 5% MM
            # unless asset loses >95%, while preserving exact lifecycle ex-ante stop semantics.
            stop_px, qty = apply_effective_order_filter(
                instrument=bundle.instrument,
                ts_ms=ctx.available_ms,
                raw_stop=terms.tick,
                raw_qty=raw_qty,
                ref_price=ctx.perp_close,
                side=1,
                base_terms=terms,
                schedule=schedule,
            )
            ep_id = f"passive_bh:{ctx.close_ms}:L"
            if qty <= 0 or ctx.mark_close <= stop_px:
                opp_log.append(
                    OpportunityLogEntry(
                        episode_id=ep_id,
                        study_id=study_id,
                        policy_id=policy_id,
                        direction=1,
                        origin_time_ms=ctx.close_ms,
                        decision_time_ms=ctx.available_ms,
                        disposition="REJECTED_MARGIN",
                        notes="below_min_lot_or_notional",
                    )
                )
                return ()
            key = f"{policy_id}:bh1"
            opp_log.append(
                OpportunityLogEntry(
                    episode_id=ep_id,
                    study_id=study_id,
                    policy_id=policy_id,
                    direction=1,
                    origin_time_ms=ctx.close_ms,
                    decision_time_ms=ctx.available_ms,
                    disposition="FILLED",
                    entry_order_key=key,
                    planned_stop=stop_px,
                )
            )
            return (Intent(key, qty, stop_px),)

        return policy, opp_log

    return factory


@exact
def evaluate_replay(
    bundle: BarReplayBundle,
    policy_factory: Callable[
        [BarReplayBundle], tuple[Callable[[Record, State], Any], list[OpportunityLogEntry]]
    ],
    *,
    study_id: str,
    policy_id: str,
    initial_cash: Decimal,
    terms: Terms,
    cost_spec: ExecutionCostSpec,
    scenario: Scenario,
    retain_steps: bool = True,
) -> ReplayEvaluation:
    """Run one fresh independent lifecycle replay with shared bar budget & verified accounting."""
    policy_fn, opp_log = policy_factory(bundle)
    execution = cost_spec.to_lifecycle_execution()
    steps = _run_shared_budget_replay(
        bundle,
        policy_fn,
        initial_cash=initial_cash,
        terms=terms,
        execution=execution,
        scenario=scenario,
    )
    verify_conservation(steps, initial_cash)
    capacity_audit = verify_per_bar_capacity_conservation(bundle, steps)

    all_postings = [p for s in steps for p in s.postings]
    gross, spread_c, slip_c, gap_c, fee_c, fund_p = _decompose_posting_costs(
        all_postings, cost_spec
    )
    final_nav = steps[-1].state.nav
    total_net_pnl = final_nav - initial_cash
    reconstructed_pnl = gross - spread_c - slip_c - gap_c - fee_c + fund_p
    conservation_err = (
        abs(total_net_pnl - reconstructed_pnl) if steps[-1].state.quantity == 0 else ZERO
    )
    if conservation_err != 0:
        raise ResearchError(
            f"Cost decomposition conservation error: {total_net_pnl} != {reconstructed_pnl}"
        )
    conservation_err = ZERO

    total_eval_ms = max(1, bundle.eval_end_ms - bundle.eval_start_ms)
    occupied_ms = 0
    weighted_exposure = ZERO
    capital_time_usdt_ms = ZERO
    mark_gap_unresolved = False

    prev_t: int | None = None
    prev_state: State | None = None
    prev_mark = ZERO
    for step in steps:
        t_ms = step.record.time_ms
        if prev_t is not None and prev_state is not None:
            if prev_state.quantity != 0 or prev_state.orders:
                for g_open, g_close in bundle.mark_gap_windows:
                    if prev_t <= g_open and t_ms >= g_close:
                        mark_gap_unresolved = True
            ov_start = max(prev_t, bundle.eval_start_ms)
            ov_end = min(t_ms, bundle.eval_end_ms)
            if ov_end > ov_start:
                dt = ov_end - ov_start
                if prev_state.quantity != 0 or prev_state.orders:
                    occupied_ms += dt
                    cap_used = prev_state.margin + prev_state.reserved
                    capital_time_usdt_ms += cap_used * D(dt)
                if prev_state.nav > 0 and prev_state.quantity != 0:
                    exp_frac = abs(prev_state.quantity * prev_mark) / prev_state.nav
                    weighted_exposure += exp_frac * D(dt)
        prev_t = t_ms
        prev_state = step.state
        prev_mark = step.record.value.mark

    episodes = _reconcile_episodes(steps, opp_log, cost_spec)
    (
        daily_returns,
        mean_daily,
        compounded_daily,
        flat_days,
        active_days,
        max_dd,
        max_intraday_dd,
        worst_daily,
    ) = _compute_daily_metrics(
        steps,
        initial_cash=initial_cash,
        eval_start_ms=bundle.eval_start_ms,
        eval_end_ms=bundle.eval_end_ms,
    )

    filled_eps = [e for e in episodes if e.disposition == "FILLED"]
    displaced_eps = [e for e in episodes if e.disposition == "DISPLACED_OCCUPIED"]
    nonfill_eps = [e for e in episodes if e.disposition != "FILLED"]
    forced_count = sum(1 for p in all_postings if p.phase == "FORCED")
    terminal_flattened = any(p.phase == "TERMINAL" for p in all_postings)
    cap_time_days = capital_time_usdt_ms / D(DAY)
    roct = (total_net_pnl / cap_time_days) if cap_time_days > 0 else ZERO

    quality_labels = tuple(sorted({s.record.quality for s in steps}))
    metrics = AccountMetrics(
        study_id=study_id,
        policy_id=policy_id,
        instrument=bundle.instrument,
        calendar_start_ms=bundle.eval_start_ms,
        calendar_end_ms=bundle.eval_end_ms,
        scenario=scenario,
        cost_scenario=cost_spec.name,
        latency_activation_ms=terms.activation_ms,
        intrabar_probe_order=bundle.intrabar_probe_order,
        quality_labels_seen=quality_labels,
        risk_basis_definition="EX_ANTE_PLANNED_DECISION_QUOTE_TO_STOP",
        initial_cash=initial_cash,
        final_nav=final_nav,
        total_net_pnl=total_net_pnl,
        compounded_return=(final_nav / initial_cash) - D(1),
        arithmetic_mean_daily_return=mean_daily,
        compounded_from_daily=compounded_daily,
        total_days=len(daily_returns),
        flat_days=flat_days,
        active_days=active_days,
        max_drawdown=max_dd,
        max_intraday_drawdown=max_intraday_dd,
        worst_daily_return=worst_daily,
        gross_price_pnl=gross,
        spread_proxy_cost=spread_c,
        slippage_cost=slip_c,
        forced_gap_cost=gap_c,
        fee_cost=fee_c,
        funding_pnl=fund_p,
        accounting_conservation_error=conservation_err,
        total_planned_risk=sum((e.r0_planned for e in filled_eps), ZERO),
        total_filled_risk=sum((e.r_filled for e in filled_eps), ZERO),
        max_peak_risk=max((e.r_peak for e in filled_eps), default=ZERO),
        occupied_time_fraction=D(occupied_ms) / D(total_eval_ms),
        avg_marked_exposure_fraction=weighted_exposure / D(total_eval_ms),
        capital_time_usdt_days=cap_time_days,
        return_on_capital_time=roct,
        originating_opportunities=len(episodes),
        filled_episodes=len(filled_eps),
        nonfill_opportunities=len(nonfill_eps),
        displaced_opportunities=len(displaced_eps),
        forced_liquidations=forced_count,
        insolvent=steps[-1].state.insolvent,
        terminal_flattened=terminal_flattened,
        mark_gap_exposure_unresolved=mark_gap_unresolved,
        capacity_overflow_unresolved=capacity_audit.capacity_overflow_unresolved,
        capacity_audit=capacity_audit,
        daily_returns=daily_returns,
    )
    return ReplayEvaluation(
        steps=steps if retain_steps else (),
        episodes=episodes,
        account=metrics,
    )


@exact
def compare_study_runs(
    bundle: BarReplayBundle,
    *,
    study_id: str,
    candidate_eval: ReplayEvaluation,
    control_eval: ReplayEvaluation,
    initial_cash: Decimal,
    terms: Terms,
    cost_spec: ExecutionCostSpec,
    scenario: Scenario,
    include_passive_buy_hold: bool = False,
    retain_comparator_steps: bool = False,
) -> StudyComparisonReport:
    """Build both conditional/common-state comparison and complete account comparator."""
    cash_eval = evaluate_replay(
        bundle,
        lambda _b: (lambda _r, _s: (), []),
        study_id=study_id,
        policy_id="CASH_COMPARATOR",
        initial_cash=initial_cash,
        terms=terms,
        cost_spec=cost_spec,
        scenario=scenario,
        retain_steps=retain_comparator_steps,
    )

    cand_by_id = {e.episode_id: e for e in candidate_eval.episodes}
    ctrl_by_id = {e.episode_id: e for e in control_eval.episodes}
    all_ids = tuple(dict.fromkeys([*cand_by_id.keys(), *ctrl_by_id.keys()]))

    both_filled = cand_only = ctrl_only = neither = 0
    cand_disp: dict[str, int] = {}
    ctrl_disp: dict[str, int] = {}
    missed_ctrl_pnl = ZERO
    missed_ctrl_r = ZERO

    for ep_id in all_ids:
        ce = cand_by_id.get(ep_id)
        ke = ctrl_by_id.get(ep_id)
        c_status = ce.disposition if ce is not None else "EXPIRED_UNFILLED"
        k_status = ke.disposition if ke is not None else "EXPIRED_UNFILLED"
        cand_disp[c_status] = cand_disp.get(c_status, 0) + 1
        ctrl_disp[k_status] = ctrl_disp.get(k_status, 0) + 1
        c_fill = c_status == "FILLED"
        k_fill = k_status == "FILLED"
        if c_fill and k_fill:
            both_filled += 1
        elif c_fill and not k_fill:
            cand_only += 1
        elif not c_fill and k_fill:
            ctrl_only += 1
            if ke is not None:
                missed_ctrl_pnl += ke.net_pnl
                missed_ctrl_r += ke.net_r_on_planned
        else:
            neither += 1

    n_orig = len(all_ids)
    cand_total_r = sum((e.net_r_on_planned for e in candidate_eval.episodes), ZERO)
    ctrl_total_r = sum((e.net_r_on_planned for e in control_eval.episodes), ZERO)
    cand_filled_n = candidate_eval.account.filled_episodes
    ctrl_filled_n = control_eval.account.filled_episodes

    cand_r_orig = (cand_total_r / D(n_orig)) if n_orig > 0 else ZERO
    ctrl_r_orig = (ctrl_total_r / D(n_orig)) if n_orig > 0 else ZERO
    cand_r_fill = (cand_total_r / D(cand_filled_n)) if cand_filled_n > 0 else ZERO
    ctrl_r_fill = (ctrl_total_r / D(ctrl_filled_n)) if ctrl_filled_n > 0 else ZERO

    common = CommonStateComparison(
        study_id=study_id,
        candidate_id=candidate_eval.account.policy_id,
        control_id=control_eval.account.policy_id,
        scenario=scenario,
        cost_scenario=cost_spec.name,
        total_originating_opportunities=n_orig,
        both_filled=both_filled,
        candidate_only_filled=cand_only,
        control_only_filled=ctrl_only,
        neither_filled=neither,
        candidate_displaced_count=candidate_eval.account.displaced_opportunities,
        control_displaced_count=control_eval.account.displaced_opportunities,
        candidate_nonfill_count=candidate_eval.account.nonfill_opportunities,
        control_nonfill_count=control_eval.account.nonfill_opportunities,
        candidate_net_r_per_originating_opp=cand_r_orig,
        control_net_r_per_originating_opp=ctrl_r_orig,
        paired_delta_r_per_originating_opp=cand_r_orig - ctrl_r_orig,
        candidate_net_r_per_filled_trade=cand_r_fill,
        control_net_r_per_filled_trade=ctrl_r_fill,
        missed_entry_control_pnl_usdt=missed_ctrl_pnl,
        missed_entry_control_r=missed_ctrl_r,
        candidate_disposition_counts=MappingProxyType(cand_disp),
        control_disposition_counts=MappingProxyType(ctrl_disp),
    )

    passive_account: AccountMetrics | None = None
    passive_price_only_ret: Decimal | None = None
    if include_passive_buy_hold:
        passive_eval = evaluate_replay(
            bundle,
            make_passive_buy_hold_policy(
                study_id=study_id,
                policy_id=f"PASSIVE_{bundle.instrument}_1X_BUY_HOLD",
                terms=terms,
                cost_spec=cost_spec,
            ),
            study_id=study_id,
            policy_id=f"PASSIVE_{bundle.instrument}_1X_BUY_HOLD",
            initial_cash=initial_cash,
            terms=terms,
            cost_spec=cost_spec,
            scenario=scenario,
            retain_steps=retain_comparator_steps,
        )
        passive_account = passive_eval.account
        eval_ctx = [
            bundle.context_by_source[s]
            for s in bundle.decision_sources
            if bundle.context_by_source[s].in_eval_window
        ]
        if eval_ctx:
            start_px = eval_ctx[0].perp_close
            end_px = bundle.records[-1].value.mark
            if start_px > 0:
                passive_price_only_ret = (end_px / start_px) - D(1)

    return StudyComparisonReport(
        study_id=study_id,
        candidate=candidate_eval,
        control=control_eval,
        cash_account=cash_eval.account,
        common_state=common,
        account_delta_net_pnl=candidate_eval.account.total_net_pnl
        - control_eval.account.total_net_pnl,
        account_delta_compounded_return=candidate_eval.account.compounded_return
        - control_eval.account.compounded_return,
        passive_buy_hold_account=passive_account,
        passive_price_only_reference_return=passive_price_only_ret,
        passive_episodes=passive_eval.episodes if include_passive_buy_hold else (),
    )


def detect_ranking_reversal(reports: Sequence[StudyComparisonReport]) -> bool:
    """Return True if candidate vs control net P&L ranking reverses across paired scenarios."""
    signs = set()
    for rep in reports:
        delta = rep.account_delta_net_pnl
        if delta > 0:
            signs.add(1)
        elif delta < 0:
            signs.add(-1)
    return len(signs) > 1
