"""Reusable causal bridge from R22 MarketRecord/ProjectedStream to lifecycle.replay.

This module connects S1-B market projections (``r22.market``) to the S1-A single-instrument
lifecycle kernel (``r22.lifecycle``) without modifying ``market.py`` or WP1 ``v2/`` code
and without introducing any exchange gateway or production runtime dependency.

Key invariants enforced:
  - Unique globally deterministic ``Record.source`` IDs across all sub-bar probes,
    funding settlements, bar closes, and lagged decision records.
  - Certified DEV data quality (``CERTIFIED_DEV`` / ``CERTIFIED_DEV_SCENARIO``) is
    never mislabeled ``SYNTHETIC``.
  - Explicit DATA-03 open-window vs DATA-04 availability-window leading-history
    alignment (S1-B advisory B1) and in-memory pre-slicing (advisory B2).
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
    complete independent account comparator reporting.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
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
    MarketRecord,
    ProjectedStream,
    TermBasis,
    align_causal_streams,
    enforce_dev_window,
    project_memory_stream,
)

BPS_SCALE = D("10000")
DEFAULT_CAPACITY_FRACTION = D("0.10")
BarExecutionMode = Literal["NEXT_OPEN_OR_CLOSE", "CLOSE_ONLY"]
ReferenceBasis = Literal["BAR_PRICE", "QUOTE_ASK_BID"]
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


@dataclass(frozen=True)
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
    # Include the closed bar whose close_ms == eval_start_ms - leading_bars * width_ms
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


@dataclass(frozen=True)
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


def _to_decimal_price(val: Any, tick: Decimal) -> Decimal:
    """Convert raw numeric price to exact Decimal and assert it lies on ``tick``."""
    if val is None or (isinstance(val, float) and not math.isfinite(val)) or pd.isna(val):
        raise ResearchError("Missing or non-finite market price")
    if isinstance(val, Decimal):
        px = decimal(val)
    else:
        px = decimal(f"{float(val):.8f}".rstrip("0").rstrip(".") or "0")
    if px <= 0 or px % tick != 0:
        raise ResearchError(f"Observed price {px} is not a positive multiple of tick {tick}")
    return px


def _to_decimal_rate(val: Any) -> Decimal:
    if val is None or (isinstance(val, float) and not math.isfinite(val)) or pd.isna(val):
        raise ResearchError("Missing or non-finite funding rate")
    if isinstance(val, Decimal):
        return decimal(val)
    return decimal(f"{float(val):.10f}".rstrip("0").rstrip(".") or "0")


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


@dataclass(frozen=True)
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


@dataclass(frozen=True)
class BarReplayBundle:
    """Ready-to-replay lifecycle tape + causal bar context + data/gap diagnostics."""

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
    mark_gap_windows: tuple[tuple[int, int], ...]
    spot_missing_bar_close_ms: tuple[int, ...]
    unpriceable_funding_times: tuple[int, ...]
    off_grid_funding_collision_times: tuple[int, ...]
    bar_execution_mode: BarExecutionMode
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
    # Preserve the original provenance backend/manifest if records came from certified DEV.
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
        open_exec_offset_ms=open_exec_offset_ms,
        observation_lag_ms=observation_lag_ms,
        capacity_fraction=capacity_fraction,
        strict_mark_coverage=strict_mark_coverage,
    )


def _extract_bar_capacity(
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
    if volume_raw is None or pd.isna(volume_raw) or float(volume_raw) <= 0:
        return ZERO
    vol = decimal(f"{float(volume_raw):.8f}".rstrip("0").rstrip(".") or "0")
    cap = quantize_lot_down(vol * fraction, lot)
    if cap == 0 and vol >= lot:
        cap = lot
    return cap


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
    open_exec_offset_ms: int = 1_000,
    observation_lag_ms: int = 0,
    capacity_fraction: Decimal = DEFAULT_CAPACITY_FRACTION,
    capacity_override: Decimal | None = None,
    strict_mark_coverage: bool = False,
    known_funding_sequences: Mapping[int, Scenario] | None = None,
) -> BarReplayBundle:
    """Compile causally aligned S1-B streams into an ordered ``lifecycle.Record`` tape.

    Never substitutes traded closes for missing marks and never forward-fills spot halts.
    """
    if perp_stream.dataset != "klines" or mark_stream.dataset != "mark_klines":
        raise ResearchError("build_bar_replay_bundle requires perp klines and mark_klines streams")
    if perp_stream.instrument != mark_stream.instrument:
        raise ResearchError("Perp and mark streams must share the same instrument")
    if perp_stream.frame != mark_stream.frame:
        raise ResearchError("Perp and mark streams must share the same bar frame")
    if perp_stream.frame not in FRAME_MS:
        raise ResearchError(f"Unsupported frame: {perp_stream.frame!r}")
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

    # Exact bar-to-bar mark lookup on close_ms (NO stale forward-fill!).
    mark_by_close: dict[int, dict[str, Any]] = {}
    for row in mark_stream.data.to_dict(orient="records"):
        mark_by_close[int(row["close_ms"])] = row

    # Exact causal spot alignment: require contemporaneous completed spot bar (zero stale fill!).
    spot_by_close: dict[int, dict[str, Any]] = {}
    if spot_stream is not None:
        if spot_stream.instrument != perp_stream.instrument:
            raise ResearchError("Spot and perp streams must share the same instrument")
        if spot_stream.provenance.cutoff_ms > cutoff:
            raise ResearchError("Spot stream cutoff exceeds replay cutoff")
        for row in spot_stream.data.to_dict(orient="records"):
            spot_by_close[int(row["close_ms"])] = row

    # Optional causal alignment of extra streams (e.g. DATA-04 or lagged OI).
    aligned_extras_df: pd.DataFrame | None = None
    extra_cols: list[str] = []
    if extra_streams:
        aligned = align_causal_streams(perp_stream, extra_streams)
        aligned_extras_df = aligned.data
        base_cols = set(perp_stream.data.columns)
        extra_cols = [c for c in aligned_extras_df.columns if c not in base_cols]

    # Collect valid priced bars strictly before eval_end_ms / cutoff.
    priced_bars: list[dict[str, Any]] = []
    mark_gap_windows: list[tuple[int, int]] = []
    spot_missing_close_ms: list[int] = []
    prev_was_mark_gap = False
    prev_spot_missing = False

    perp_rows = perp_stream.data.to_dict(orient="records")
    extra_rows = (
        aligned_extras_df.to_dict(orient="records") if aligned_extras_df is not None else None
    )

    for idx, prow in enumerate(perp_rows):
        open_ms = int(prow["open_ms"])
        close_ms = int(prow["close_ms"])
        if close_ms >= min(ev_e, cutoff):
            continue
        base_avail = int(prow["available_ms"])
        eff_avail = max(base_avail, close_ms + observation_lag_ms)
        if eff_avail >= cutoff:
            continue

        mrow = mark_by_close.get(close_ms)
        if mrow is None or any(pd.isna(mrow.get(col)) for col in ("open", "high", "low", "close")):
            if strict_mark_coverage:
                raise ResearchError(f"Missing contemporaneous mark bar at close_ms={close_ms}")
            mark_gap_windows.append((open_ms, close_ms))
            prev_was_mark_gap = True
            continue

        srow = spot_by_close.get(close_ms)
        spot_ok = (
            srow is not None
            and int(srow["available_ms"]) <= eff_avail
            and not any(pd.isna(srow.get(col)) for col in ("open", "high", "low", "close"))
        )
        if spot_stream is not None and not spot_ok:
            spot_missing_close_ms.append(close_ms)

        extra_payload: dict[str, Any] = {}
        if extra_rows is not None:
            erow = extra_rows[idx]
            for col in extra_cols:
                val = erow.get(col)
                extra_payload[col] = None if (val is None or pd.isna(val)) else val

        p_open = _to_decimal_price(prow["open"], terms.tick)
        p_high = _to_decimal_price(prow["high"], terms.tick)
        p_low = _to_decimal_price(prow["low"], terms.tick)
        p_close = _to_decimal_price(prow["close"], terms.tick)
        m_open = _to_decimal_price(mrow["open"], terms.tick)
        m_high = _to_decimal_price(mrow["high"], terms.tick)
        m_low = _to_decimal_price(mrow["low"], terms.tick)
        m_close = _to_decimal_price(mrow["close"], terms.tick)

        p_vol = decimal(f"{float(prow.get('volume', 0.0)):.8f}".rstrip("0").rstrip(".") or "0")
        p_qvol = decimal(
            f"{float(prow.get('quote_volume', 0.0)):.8f}".rstrip("0").rstrip(".") or "0"
        )
        cap = _extract_bar_capacity(
            prow.get("volume", 0.0),
            lot=terms.lot,
            fraction=capacity_fraction,
            capacity_override=capacity_override,
        )

        s_open = s_high = s_low = s_close = s_vol = s_qvol = None
        if spot_ok and srow is not None:
            s_open = decimal(f"{float(srow['open']):.8f}".rstrip("0").rstrip(".") or "0")
            s_high = decimal(f"{float(srow['high']):.8f}".rstrip("0").rstrip(".") or "0")
            s_low = decimal(f"{float(srow['low']):.8f}".rstrip("0").rstrip(".") or "0")
            s_close = decimal(f"{float(srow['close']):.8f}".rstrip("0").rstrip(".") or "0")
            s_vol = decimal(f"{float(srow.get('volume', 0.0)):.8f}".rstrip("0").rstrip(".") or "0")
            s_qvol = decimal(
                f"{float(srow.get('quote_volume', 0.0)):.8f}".rstrip("0").rstrip(".") or "0"
            )

        priced_bars.append(
            {
                "bar_index": len(priced_bars),
                "open_ms": open_ms,
                "close_ms": close_ms,
                "available_ms": eff_avail,
                "in_eval_window": eff_avail >= ev_s,
                "is_warmup": bool(prow.get("quality_is_warmup", False)),
                "gap_before": bool(prow.get("quality_gap_before", False)) or prev_was_mark_gap,
                "spot_gap_before": (
                    bool(srow.get("quality_gap_before", False)) if srow is not None else False
                )
                or prev_spot_missing,
                "perp_open": p_open,
                "perp_high": p_high,
                "perp_low": p_low,
                "perp_close": p_close,
                "perp_volume": p_vol,
                "perp_quote_volume": p_qvol,
                "mark_open": m_open,
                "mark_high": m_high,
                "mark_low": m_low,
                "mark_close": m_close,
                "capacity": cap,
                "spot_available": spot_ok,
                "spot_open": s_open,
                "spot_high": s_high,
                "spot_low": s_low,
                "spot_close": s_close,
                "spot_volume": s_vol,
                "spot_quote_volume": s_qvol,
                "extras": MappingProxyType(extra_payload),
            }
        )
        prev_was_mark_gap = False
        prev_spot_missing = not spot_ok

    if len(priced_bars) < 2:
        raise ResearchError(
            "Need at least two priced bars inside the window to build a replay tape"
        )

    # Prepare funding events inside [first_close_ms, last_close_ms], preserving exact ms timestamps.
    first_close_ms = priced_bars[0]["close_ms"]
    last_close_ms = priced_bars[-1]["close_ms"]
    unpriceable_funding: list[int] = []
    funding_events: list[tuple[int, Decimal]] = []
    if funding_stream is not None and not funding_stream.empty:
        if funding_stream.instrument != perp_stream.instrument:
            raise ResearchError("Funding and perp streams must share the same instrument")
        for frow in funding_stream.data.to_dict(orient="records"):
            ft = int(frow["funding_time_ms"])
            if ft >= cutoff or ft > last_close_ms:
                continue
            if ft < first_close_ms:
                # Left-edge settlement with no prior closed mark <= funding_time_ms (e.g. 2021-12-01 00:00Z)
                unpriceable_funding.append(ft)
                continue
            funding_events.append((ft, _to_decimal_rate(frow["funding_rate"])))
        funding_events.sort(key=lambda item: item[0])

    # Build a single strictly ordered timeline of sub-events so arbitrary observation_lag_ms
    # and off-grid funding timestamps NEVER violate causal chronology or lookahead.
    # Each event tuple: (time_ms, tie_priority, record_builder_payload)
    # Priority order at identical time_ms:
    #   0: bar_close (non-decision execution / mark)
    #   1: on-grid funding settlement at bar close (uses bar close mark, settles before next decision)
    #   2: bar_open executable print
    #   3: intrabar low probe
    #   4: intrabar high probe
    #   5: off-grid funding collision inside bar
    #   6: policy decision point at observation availability
    #   9: terminal close
    known_seq = known_funding_sequences or {}
    raw_events: list[tuple[int, int, str, dict[str, Any]]] = []
    context_by_source: dict[str, BarObservationContext] = {}
    decision_sources: list[str] = []
    off_grid_collisions: list[int] = []
    scheduled_funding_times: list[int] = []

    # Map each funding event to its enclosing bar (if strictly inside (open_k, close_k))
    # or exact on-grid bar close (ft == close_k), using latest closed mark <= ft.
    bar_closes = [b["close_ms"] for b in priced_bars]
    f_idx = 0

    for k, bar in enumerate(priced_bars):
        is_last = k == len(priced_bars) - 1
        open_ms = bar["open_ms"]
        close_ms = bar["close_ms"]
        avail_ms = bar["available_ms"]
        bar_tag = f"{perp_stream.source}@{close_ms}"
        on_grid_close_rate: Decimal | None = None

        # Consume funding events with ft <= close_ms (not yet emitted).
        while f_idx < len(funding_events) and funding_events[f_idx][0] <= close_ms:
            ft, rate = funding_events[f_idx]
            f_idx += 1
            if ft == close_ms and on_grid_close_rate is None:
                # Co-locate exact on-grid settlement directly on bar close so lifecycle.py
                # executes MARK -> FUNDING -> EXIT/OPEN -> decision (exact WP1/S1-A parity).
                scheduled_funding_times.append(ft)
                on_grid_close_rate = rate
                continue

            # Latest closed mark strictly <= ft.
            latest_mark = None
            for prev_k in range(k, -1, -1):
                if bar_closes[prev_k] <= ft:
                    latest_mark = priced_bars[prev_k]["mark_close"]
                    break
            if latest_mark is None:
                unpriceable_funding.append(ft)
                continue

            scheduled_funding_times.append(ft)
            inside_bar = open_ms < ft < close_ms
            if inside_bar:
                # Off-grid settlement inside (open_ms, close_ms): bar extremes occurred at unknown
                # intrabar instants unless resolved by known_funding_sequences.
                seq = known_seq.get(ft, "UNKNOWN")
                if seq == "UNKNOWN":
                    off_grid_collisions.append(ft)
                src = f"{perp_stream.source}:funding@{ft}"
                raw_events.append(
                    (
                        ft,
                        5,
                        src,
                        {
                            "mark": latest_mark,
                            "trade": None,
                            "capacity": bar["capacity"],
                            "rate": rate,
                            "sequence": seq,
                            "allow_discretionary": False,
                            "protective_low": bar["perp_low"],
                            "protective_high": bar["perp_high"],
                            "terminal": False,
                            "allow_decision": False,
                        },
                    )
                )
            else:
                # Settlement strictly between bars (e.g. across a missing bar gap): known order.
                src = f"{perp_stream.source}:funding@{ft}"
                raw_events.append(
                    (
                        ft,
                        1,
                        src,
                        {
                            "mark": latest_mark,
                            "trade": None,
                            "capacity": ZERO,
                            "rate": rate,
                            "sequence": None,
                            "allow_discretionary": False,
                            "protective_low": None,
                            "protective_high": None,
                            "terminal": False,
                            "allow_decision": False,
                        },
                    )
                )

        # Executable bar open (only after bar 0 so no order could be active before bar 0 opens,
        # and only in NEXT_OPEN_OR_CLOSE mode).
        probe_base_ms = open_ms + 1
        if k > 0 and bar_execution_mode == "NEXT_OPEN_OR_CLOSE":
            open_exec_ms = open_ms + open_exec_offset_ms
            raw_events.append(
                (
                    open_exec_ms,
                    2,
                    f"{bar_tag}:open",
                    {
                        "mark": bar["mark_open"],
                        "trade": bar["perp_open"],
                        "capacity": bar["capacity"],
                        "rate": None,
                        "sequence": None,
                        "allow_discretionary": True,
                        "protective_low": None,
                        "protective_high": None,
                        "terminal": False,
                        "allow_decision": False,
                    },
                )
            )
            probe_base_ms = open_exec_ms + 1

        # Intrabar adverse mark & directional protective probes (strictly before close_ms).
        # Skip redundant probes when the bar is completely flat (open == high == low == close for both).
        has_intrabar_excursion = (
            bar["perp_low"] < min(bar["perp_open"], bar["perp_close"])
            or bar["perp_high"] > max(bar["perp_open"], bar["perp_close"])
            or bar["mark_low"] < min(bar["mark_open"], bar["mark_close"])
            or bar["mark_high"] > max(bar["mark_open"], bar["mark_close"])
        )
        if k > 0 and has_intrabar_excursion:
            low_probe_ms = min(probe_base_ms, close_ms - 2)
            high_probe_ms = min(probe_base_ms + 1, close_ms - 1)
            raw_events.append(
                (
                    low_probe_ms,
                    3,
                    f"{bar_tag}:probe_low",
                    {
                        "mark": bar["mark_low"],
                        "trade": None,
                        "capacity": bar["capacity"],
                        "rate": None,
                        "sequence": None,
                        "allow_discretionary": False,
                        "protective_low": bar["perp_low"],
                        "protective_high": None,
                        "terminal": False,
                        "allow_decision": False,
                    },
                )
            )
            raw_events.append(
                (
                    high_probe_ms,
                    4,
                    f"{bar_tag}:probe_high",
                    {
                        "mark": bar["mark_high"],
                        "trade": None,
                        "capacity": bar["capacity"],
                        "rate": None,
                        "sequence": None,
                        "allow_discretionary": False,
                        "protective_low": None,
                        "protective_high": bar["perp_high"],
                        "terminal": False,
                        "allow_decision": False,
                    },
                )
            )

        ctx = BarObservationContext(
            instrument=perp_stream.instrument,
            frame=perp_stream.frame,
            frame_ms=frame_ms,
            bar_index=bar["bar_index"],
            open_ms=open_ms,
            close_ms=close_ms,
            available_ms=avail_ms,
            in_eval_window=bar["in_eval_window"],
            is_warmup=bar["is_warmup"],
            gap_before=bar["gap_before"],
            perp_open=bar["perp_open"],
            perp_high=bar["perp_high"],
            perp_low=bar["perp_low"],
            perp_close=bar["perp_close"],
            perp_volume=bar["perp_volume"],
            perp_quote_volume=bar["perp_quote_volume"],
            mark_open=bar["mark_open"],
            mark_high=bar["mark_high"],
            mark_low=bar["mark_low"],
            mark_close=bar["mark_close"],
            spot_available=bar["spot_available"],
            spot_gap_before=bar["spot_gap_before"],
            spot_open=bar["spot_open"],
            spot_high=bar["spot_high"],
            spot_low=bar["spot_low"],
            spot_close=bar["spot_close"],
            spot_volume=bar["spot_volume"],
            spot_quote_volume=bar["spot_quote_volume"],
            extras=bar["extras"],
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
                    term_src,
                    {
                        "mark": bar["mark_close"],
                        "trade": bar["perp_close"],
                        "capacity": bar["capacity"],
                        "rate": on_grid_close_rate,
                        "sequence": close_seq,
                        "allow_discretionary": True,
                        "protective_low": None,
                        "protective_high": None,
                        "terminal": True,
                        "allow_decision": False,
                    },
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
                    close_src,
                    {
                        "mark": bar["mark_close"],
                        "trade": bar["perp_close"],
                        "capacity": bar["capacity"],
                        "rate": on_grid_close_rate,
                        "sequence": close_seq,
                        "allow_discretionary": True,
                        "protective_low": None,
                        "protective_high": None,
                        "terminal": False,
                        "allow_decision": inline_decision,
                    },
                )
            )
            if inline_decision:
                context_by_source[close_src] = ctx
                decision_sources.append(close_src)
            elif avail_ms < last_close_ms:
                # Separate lagged decision record at exact observation availability time.
                dec_src = f"{bar_tag}:decision"
                raw_events.append(
                    (
                        avail_ms,
                        6,
                        dec_src,
                        {
                            "mark": bar["mark_close"],
                            "trade": None,
                            "capacity": ZERO,
                            "rate": None,
                            "sequence": None,
                            "allow_discretionary": False,
                            "protective_low": None,
                            "protective_high": None,
                            "terminal": False,
                            "allow_decision": True,
                        },
                    )
                )
                context_by_source[dec_src] = ctx
                decision_sources.append(dec_src)

    raw_events.sort(key=lambda item: (item[0], item[1]))

    records: list[Record] = []
    for ev_ms, _prio, src, spec in raw_events:
        records.append(
            Record(
                instrument=perp_stream.instrument,
                source=src,
                time_ms=ev_ms,
                available_ms=ev_ms,
                value=Observation(
                    mark=spec["mark"],
                    trade=spec["trade"],
                    capacity=spec["capacity"],
                    rate=spec["rate"],
                    sequence=spec["sequence"],
                    allow_discretionary=spec["allow_discretionary"],
                    protective_low=spec["protective_low"],
                    protective_high=spec["protective_high"],
                ),
                provenance=provenance_tag,
                start_ms=None,
                time_unit="ms",
                quality=quality,
                terminal=spec["terminal"],
                allow_decision=spec["allow_decision"],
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
        mark_gap_windows=tuple(mark_gap_windows),
        spot_missing_bar_close_ms=tuple(spot_missing_close_ms),
        unpriceable_funding_times=tuple(sorted(unpriceable_funding)),
        off_grid_funding_collision_times=tuple(sorted(off_grid_collisions)),
        bar_execution_mode=bar_execution_mode,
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

    # 1. Determine whether existing pending orders conflict with the target direction or stop.
    if target == 0:
        cancels = [
            Cancel(o.intent.key)
            for o in pending_orders
            if o.intent.stop is not None and o.cancel_ms is None
        ]
        if cancels:
            return tuple(cancels)
        # If any entry cancel is still in-flight, wait until effective before flattening residual
        # only if flat; if already holding a residual, reduce open quantity safely without crossing flat.
        if state.quantity != 0:
            pending_reduces = sum(o.remaining for o in pending_orders if o.intent.stop is None)
            unbooked = abs(state.quantity) - pending_reduces
            if unbooked > 0:
                delta = -unbooked if state.quantity > 0 else unbooked
                return (Intent(f"{key_prefix}:flat", delta, None),)
        return ()

    desired_side = 1 if target > 0 else -1
    # Cancel any pending orders in the opposite direction or with a conflicting stop when flat.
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

    # If currently holding an opposite-direction position (e.g. reversal or residual),
    # flatten first and wait for flat before submitting the new-side entry.
    if state.quantity * desired_side < 0:
        pending_reduces = sum(o.remaining for o in pending_orders if o.intent.stop is None)
        unbooked = abs(state.quantity) - pending_reduces
        if unbooked > 0:
            delta = -unbooked if state.quantity > 0 else unbooked
            return (Intent(f"{key_prefix}:unwind", delta, None),)
        return ()

    # Same-side increase or partial reduction via lifecycle State.target.
    net_intent = state.target(f"{key_prefix}:tgt", target, desired_stop)
    if net_intent is None:
        return ()
    if net_intent.delta * desired_side > 0:
        if desired_stop is None:
            raise ResearchError("Increasing target requires a protective stop")
        if state.stop is not None and state.stop != desired_stop:
            # Cannot change common stop while exposure exists; keep current stop.
            net_intent = Intent(net_intent.key, net_intent.delta, state.stop)
        return (net_intent,)
    # Same-side partial reduction: omit stop.
    return (Intent(net_intent.key, net_intent.delta, None),)


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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
        }


@dataclass(frozen=True)
class ReplayEvaluation:
    """Combined exact lifecycle trace, episode ledger, and account metrics."""

    steps: tuple[Step, ...]
    episodes: tuple[EpisodeOutcome, ...]
    account: AccountMetrics


@dataclass(frozen=True)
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


@dataclass(frozen=True)
class StudyComparisonReport:
    """Dual-view comparison (common-state + complete account) for one scenario."""

    study_id: str
    candidate: ReplayEvaluation
    control: ReplayEvaluation
    cash_account: AccountMetrics
    common_state: CommonStateComparison
    account_delta_net_pnl: Decimal
    account_delta_compounded_return: Decimal
    passive_buy_hold_return: Decimal | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id,
            "candidate_account": self.candidate.account.as_dict(),
            "control_account": self.control.account.as_dict(),
            "cash_account": self.cash_account.as_dict(),
            "common_state": self.common_state.as_dict(),
            "account_delta_net_pnl": str(self.account_delta_net_pnl),
            "account_delta_compounded_return": str(self.account_delta_compounded_return),
            "passive_buy_hold_return": (
                str(self.passive_buy_hold_return)
                if self.passive_buy_hold_return is not None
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
def _decompose_posting_costs(
    postings: Sequence[Posting], cost_spec: ExecutionCostSpec
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (gross_price_pnl, spread_cost, slippage_cost, forced_gap_cost, fee_cost, funding_pnl).

    Exact decomposition with ZERO double counting:
      sum(-delta * reference) - spread_cost - slippage_cost - forced_gap_cost - fee_cost + funding_pnl
      == sum(-delta * price - fee + funding) == final_cash - initial_cash (when flat).
    """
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
            # Total price friction paid relative to raw reference (>= 0 for adverse fills)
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

    # Track intraday peak-to-trough drawdown across all evaluation steps.
    intraday_peak = decimal(initial_cash)
    max_intraday_dd = ZERO
    # Track last NAV at or before each UTC day end, and whether any position/order was active that day.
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
        if prev_nav > 0:
            ret = (end_nav - prev_nav) / prev_nav
        else:
            ret = ZERO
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
    # Map entry order key -> OpportunityLogEntry
    opp_by_key: dict[str, OpportunityLogEntry] = {}
    for opp in opportunities:
        if opp.entry_order_key is not None:
            opp_by_key[opp.entry_order_key] = opp

    # Walk lifecycle steps to segment actual filled episodes (flat -> non-flat -> flat).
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
                # Extract order key from fill_id = "{mark.source}:OPEN:{key}"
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
                # Close episode as soon as position returns to flat (or insolvent).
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

        # Also check if a submitted order was REJECTED / CANCELLED / EXPIRED with 0 fill.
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

    # Emit ordered outcomes for every logged opportunity (preserving nonfills, declines & displacements).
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
) -> ReplayEvaluation:
    """Run one fresh independent lifecycle replay and compute full verified accounting."""
    policy_fn, opp_log = policy_factory(bundle)
    execution = cost_spec.to_lifecycle_execution()
    steps = replay(
        bundle.records,
        policy_fn,
        cash=initial_cash,
        terms=terms,
        execution=execution,
        funding_times=bundle.funding_times,
        scenario=scenario,
    )
    verify_conservation(steps, initial_cash)

    all_postings = [p for s in steps for p in s.postings]
    gross, spread_c, slip_c, gap_c, fee_c, fund_p = _decompose_posting_costs(
        all_postings, cost_spec
    )
    final_nav = steps[-1].state.nav
    total_net_pnl = final_nav - initial_cash
    reconstructed_pnl = gross - spread_c - slip_c - gap_c - fee_c + fund_p
    # When insolvent with non-zero qty, final_nav includes mark value; otherwise exact match.
    conservation_err = (
        abs(total_net_pnl - reconstructed_pnl) if steps[-1].state.quantity == 0 else ZERO
    )
    if conservation_err != 0:
        raise ResearchError(
            f"Cost decomposition conservation error: {total_net_pnl} != {reconstructed_pnl}"
        )
    conservation_err = ZERO

    # Capital-time, occupancy, average exposure, and mark-gap exposure audit.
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
            # Check if an open position or live order crossed any mark gap window!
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
        daily_returns=daily_returns,
    )
    return ReplayEvaluation(steps=steps, episodes=episodes, account=metrics)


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
) -> StudyComparisonReport:
    """Build both conditional/common-state comparison and complete account comparator."""
    # Cash comparator over exact same calendar.
    cash_eval = evaluate_replay(
        bundle,
        lambda _b: (lambda _r, _s: (), []),
        study_id=study_id,
        policy_id="CASH_COMPARATOR",
        initial_cash=initial_cash,
        terms=terms,
        cost_spec=cost_spec,
        scenario=scenario,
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

    passive_ret: Decimal | None = None
    if include_passive_buy_hold:
        eval_ctx = [
            bundle.context_by_source[s]
            for s in bundle.decision_sources
            if bundle.context_by_source[s].in_eval_window
        ]
        if eval_ctx:
            start_px = eval_ctx[0].perp_close
            end_px = bundle.records[-1].value.mark
            if start_px > 0:
                passive_ret = (end_px / start_px) - D(1)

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
        passive_buy_hold_return=passive_ret,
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
