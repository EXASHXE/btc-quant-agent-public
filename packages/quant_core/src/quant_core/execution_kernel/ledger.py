"""Append-only 6-table event telemetry ledger & Spec 3.3 execution-quality math.

100% pure Python stdlib (zero third-party imports, exact Decimal + UTC nanoseconds).
Covers:
  - Spec 3.2: All 6 append-only event tables with full lineage
    (``signal_id -> intent_id -> client_order_id -> fill_id -> markout_events``):
    1. ``intent_events``
    2. ``order_events``
    3. ``fill_events``
    4. ``markout_events`` (``<= 1s`` tick staleness; ``None`` for unsupported 5m sub-bar horizons)
    5. ``funding_events`` (strictly causal ``mark_available_ns <= settlement_ns``)
    6. ``reconciliation_events``
  - Spec 3.3: Unified exact-Decimal evaluators for Realized Slippage, Maker Fill Rates,
    Post-Fill Adverse Selection (diagnostic ONLY — never double-counted into PnL),
    Timeout Cost, Protective Gap, and paired ``ExecutionLift = PnL_observed - PnL_shadow``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, fields
from decimal import Decimal
from pathlib import Path
from typing import Any

from .contracts import (
    BPS_SCALE,
    MARKOUT_HORIZONS_MS,
    MARKOUT_MAX_TICK_STALENESS_MS,
    NS_PER_MS,
    ZERO,
    ExecLabError,
    canonical_json,
    canonical_jsonable,
    exact_decimal,
    parse_decimal,
    sha256_canonical,
    validate_utc_ms,
    validate_utc_ns,
)

# ---------------------------------------------------------------------------
# Spec 3.2 Event Schemas (Exact Decimal + UTC Nanoseconds)
# ---------------------------------------------------------------------------


def _opt_dec(val: Decimal | int | str | None, name: str) -> Decimal | None:
    if val is None:
        return None
    return parse_decimal(val, name=name)


def _opt_ns(val: int | None, name: str) -> int | None:
    if val is None:
        return None
    return validate_utc_ns(val, name=name)


@dataclass(frozen=True, slots=True)
class IntentEvent:
    """Table 1: ``intent_events`` (Spec 3.2)."""

    run_id: str
    strategy_hash: str
    config_hash: str
    signal_id: str
    pair_id: str
    parent_intent_id: str | None
    intent_id: str
    sink: str
    symbol: str
    side: int
    intent_kind: str
    origin_ms: int
    decision_ns: int
    feature_asof_ms: int
    decision_bid: Decimal | None
    decision_ask: Decimal | None
    decision_mid: Decimal | None
    decision_mark: Decimal | None
    pre_nav: Decimal
    requested_risk: Decimal
    granted_risk: Decimal
    raw_qty: Decimal
    rounded_qty: Decimal
    expected_notional: Decimal
    stop_px: Decimal | None
    order_type: str
    tif: str
    reduce_only: bool
    filter_version: str
    term_basis: str
    admission_status: str
    reject_code: str | None

    def __post_init__(self) -> None:
        if self.side not in (-1, 1):
            raise ExecLabError(f"IntentEvent side must be +/-1, got {self.side!r}")
        validate_utc_ms(self.origin_ms, name="origin_ms")
        validate_utc_ns(self.decision_ns, name="decision_ns")
        validate_utc_ms(self.feature_asof_ms, name="feature_asof_ms")
        if self.feature_asof_ms > self.origin_ms:
            raise ExecLabError("IntentEvent causal violation: feature_asof_ms > origin_ms")
        for attr in ("decision_bid", "decision_ask", "decision_mid", "decision_mark", "stop_px"):
            object.__setattr__(self, attr, _opt_dec(getattr(self, attr), attr))
        for attr in (
            "pre_nav",
            "requested_risk",
            "granted_risk",
            "raw_qty",
            "rounded_qty",
            "expected_notional",
        ):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))


@dataclass(frozen=True, slots=True)
class OrderEvent:
    """Table 2: ``order_events`` (Spec 3.2 + EXEC-01 ``replaces_order_id``)."""

    event_id: str
    intent_id: str
    client_order_id: str
    child_seq: int
    event_seq: int
    event_type: str
    order_state: str
    local_monotonic_ns: int
    local_utc_ns: int
    exchange_event_ns: int | None
    submit_ns: int | None
    ack_ns: int | None
    cancel_request_ns: int | None
    cancel_ack_ns: int | None
    order_px: Decimal | None
    original_qty: Decimal
    remaining_qty: Decimal
    cumulative_filled_qty: Decimal
    post_only: bool
    reduce_only: bool
    ttl_ms: int | None
    fallback_reason: str | None
    retry_count: int
    clock_uncertainty_ms: Decimal
    connection_epoch: int
    replaces_order_id: str | None = None
    receive_ns: int | None = None
    processing_ns: int | None = None

    def __post_init__(self) -> None:
        if type(self.child_seq) is not int or self.child_seq < 0:
            raise ExecLabError(f"child_seq must be non-negative int, got {self.child_seq!r}")
        if type(self.event_seq) is not int or self.event_seq < 0:
            raise ExecLabError(f"event_seq must be non-negative int, got {self.event_seq!r}")
        if type(self.retry_count) is not int or self.retry_count < 0:
            raise ExecLabError(f"retry_count must be non-negative int, got {self.retry_count!r}")
        if type(self.connection_epoch) is not int or self.connection_epoch < 0:
            raise ExecLabError("connection_epoch must be non-negative int")
        validate_utc_ns(self.local_monotonic_ns, name="local_monotonic_ns")
        validate_utc_ns(self.local_utc_ns, name="local_utc_ns")
        for attr in (
            "exchange_event_ns",
            "submit_ns",
            "ack_ns",
            "cancel_request_ns",
            "cancel_ack_ns",
            "receive_ns",
            "processing_ns",
        ):
            object.__setattr__(self, attr, _opt_ns(getattr(self, attr), attr))
        object.__setattr__(self, "order_px", _opt_dec(self.order_px, "order_px"))
        for attr in (
            "original_qty",
            "remaining_qty",
            "cumulative_filled_qty",
            "clock_uncertainty_ms",
        ):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))


@dataclass(frozen=True, slots=True)
class FillEvent:
    """Table 3: ``fill_events`` (Spec 3.2)."""

    fill_id: str
    intent_id: str
    client_order_id: str
    pair_id: str
    fill_ns: int
    fill_px: Decimal
    fill_qty: Decimal
    aggressor_side: int
    liquidity_role: str
    fee_amount: Decimal
    fee_asset: str
    fee_usdt: Decimal
    arrival_mid: Decimal
    pre_fill_mid: Decimal | None
    bid_px: Decimal | None
    ask_px: Decimal | None
    bid_depth: Decimal | None
    ask_depth: Decimal | None
    reference_px: Decimal
    shadow_fill_px: Decimal | None
    slippage_bps: Decimal
    protective_gap_bps: Decimal | None
    remaining_position_qty: Decimal
    protection_covered_qty: Decimal
    exchange_event_ns: int | None = None
    receive_ns: int | None = None
    processing_ns: int | None = None

    def __post_init__(self) -> None:
        if not self.fill_id:
            raise ExecLabError("FillEvent fill_id must be non-empty")
        validate_utc_ns(self.fill_ns, name="fill_ns")
        for attr in ("exchange_event_ns", "receive_ns", "processing_ns"):
            object.__setattr__(self, attr, _opt_ns(getattr(self, attr), attr))
        if self.aggressor_side not in (-1, 0, 1):
            raise ExecLabError(f"aggressor_side must be -1, 0, or +1, got {self.aggressor_side!r}")
        for attr in (
            "fill_px",
            "fill_qty",
            "fee_amount",
            "fee_usdt",
            "arrival_mid",
            "reference_px",
            "slippage_bps",
            "remaining_position_qty",
            "protection_covered_qty",
        ):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        for attr in (
            "pre_fill_mid",
            "bid_px",
            "ask_px",
            "bid_depth",
            "ask_depth",
            "shadow_fill_px",
            "protective_gap_bps",
        ):
            object.__setattr__(self, attr, _opt_dec(getattr(self, attr), attr))
        if self.fill_px <= ZERO or self.fill_qty <= ZERO:
            raise ExecLabError("FillEvent fill_px and fill_qty must be strictly positive")
        if self.arrival_mid <= ZERO or self.reference_px <= ZERO:
            raise ExecLabError("FillEvent arrival_mid and reference_px must be strictly positive")


@dataclass(frozen=True, slots=True)
class MarkoutEvent:
    """Table 4: ``markout_events`` (Spec 3.2 — diagnostic only, never interpolated on 5m bars)."""

    fill_id: str
    horizon_ms: int
    target_ns: int
    observation_ns: int | None
    mid_px: Decimal | None
    mark_px: Decimal | None
    signed_markout_bps: Decimal | None
    adverse_selection_bps: Decimal | None
    source: str
    observation_age_ms: int | None
    valid: bool

    def __post_init__(self) -> None:
        if self.horizon_ms not in MARKOUT_HORIZONS_MS:
            raise ExecLabError(
                f"MarkoutEvent horizon_ms must be in {MARKOUT_HORIZONS_MS}, got {self.horizon_ms!r}"
            )
        validate_utc_ns(self.target_ns, name="target_ns")
        object.__setattr__(self, "observation_ns", _opt_ns(self.observation_ns, "observation_ns"))
        for attr in ("mid_px", "mark_px", "signed_markout_bps", "adverse_selection_bps"):
            object.__setattr__(self, attr, _opt_dec(getattr(self, attr), attr))
        if self.observation_age_ms is not None and (
            type(self.observation_age_ms) is not int or self.observation_age_ms < 0
        ):
            raise ExecLabError(
                f"observation_age_ms must be non-negative int or None, got {self.observation_age_ms!r}"
            )
        # Enforce Spec 3.2 non-interpolation & <= 1s tick staleness invariants
        if self.source == "BAR_5M" and self.horizon_ms < 300_000 and self.valid:
            raise ExecLabError(
                "MarkoutEvent cannot mark 5m sub-bar horizon (<300000ms) valid (never interpolate)"
            )
        if (
            self.source == "TICK_QUOTE"
            and self.valid
            and (
                self.observation_age_ms is None
                or self.observation_age_ms > MARKOUT_MAX_TICK_STALENESS_MS
            )
        ):
            raise ExecLabError(
                f"TICK_QUOTE markout valid=True requires observation_age_ms <= "
                f"{MARKOUT_MAX_TICK_STALENESS_MS} ms"
            )


@dataclass(frozen=True, slots=True)
class FundingEvent:
    """Table 5: ``funding_events`` (Spec 3.2 — causal mark availability enforced)."""

    settlement_id: str
    symbol: str
    settlement_ns: int
    signed_position_qty: Decimal
    funding_rate: Decimal
    mark_px: Decimal
    mark_available_ns: int
    expected_funding: Decimal
    observed_funding: Decimal
    funding_delta: Decimal

    def __post_init__(self) -> None:
        if not self.settlement_id or not self.symbol:
            raise ExecLabError("FundingEvent settlement_id and symbol must be non-empty")
        validate_utc_ns(self.settlement_ns, name="settlement_ns")
        validate_utc_ns(self.mark_available_ns, name="mark_available_ns")
        if self.mark_available_ns > self.settlement_ns:
            raise ExecLabError(
                f"Causal funding violation: mark_available_ns ({self.mark_available_ns}) > "
                f"settlement_ns ({self.settlement_ns})"
            )
        for attr in (
            "signed_position_qty",
            "funding_rate",
            "mark_px",
            "expected_funding",
            "observed_funding",
            "funding_delta",
        ):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        if self.mark_px <= ZERO:
            raise ExecLabError("FundingEvent mark_px must be strictly positive")


@dataclass(frozen=True, slots=True)
class ReconciliationEvent:
    """Table 6: ``reconciliation_events`` (Spec 3.2)."""

    reconcile_id: str
    checkpoint_ns: int
    connection_epoch: int
    local_state_hash: str
    observed_state_hash: str
    position_diff_qty: Decimal
    open_order_diff_count: int
    cash_diff: Decimal
    fee_diff: Decimal
    protection_diff_qty: Decimal
    severity: str
    action: str
    resolved: bool
    resolution_ns: int | None

    def __post_init__(self) -> None:
        if not self.reconcile_id:
            raise ExecLabError("ReconciliationEvent reconcile_id must be non-empty")
        validate_utc_ns(self.checkpoint_ns, name="checkpoint_ns")
        if type(self.connection_epoch) is not int or self.connection_epoch < 0:
            raise ExecLabError("connection_epoch must be non-negative int")
        if type(self.open_order_diff_count) is not int or self.open_order_diff_count < 0:
            raise ExecLabError("open_order_diff_count must be non-negative int")
        object.__setattr__(self, "resolution_ns", _opt_ns(self.resolution_ns, "resolution_ns"))
        for attr in ("position_diff_qty", "cash_diff", "fee_diff", "protection_diff_qty"):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))


# ---------------------------------------------------------------------------
# Spec 3.3 Unified Execution-Quality Math (Exact Decimal)
# ---------------------------------------------------------------------------


@exact_decimal
def compute_vwap(fills: Sequence[tuple[Decimal, Decimal]]) -> Decimal:
    """Compute exact Decimal volume-weighted average price over ``(price, qty)`` pairs."""
    if not fills:
        raise ExecLabError("Cannot compute VWAP over empty fill sequence")
    total_qty = ZERO
    total_notional = ZERO
    for px, qty in fills:
        p = parse_decimal(px, name="fill_px")
        q = parse_decimal(qty, name="fill_qty")
        if p <= ZERO or q <= ZERO:
            raise ExecLabError("VWAP requires strictly positive prices and quantities")
        total_qty += q
        total_notional += p * q
    return total_notional / total_qty


@exact_decimal
def compute_realized_slippage_bps(side: int, vwap: Decimal, reference_px: Decimal) -> Decimal:
    """Spec 3.3: ``Realized Slippage = 1e4 * d * (VWAP - P_0) / P_0`` (``+`` = cost)."""
    if side not in (-1, 1):
        raise ExecLabError(f"side must be +/-1, got {side!r}")
    v = parse_decimal(vwap, name="vwap")
    p0 = parse_decimal(reference_px, name="reference_px")
    if v <= ZERO or p0 <= ZERO:
        raise ExecLabError("vwap and reference_px must be strictly positive")
    return BPS_SCALE * Decimal(side) * (v - p0) / p0


@exact_decimal
def compute_signed_markout_bps(side: int, fill_px: Decimal, mid_future: Decimal) -> Decimal:
    """Signed post-fill markout: ``+1e4 * d * (Mid_{fill+h} - P_fill) / P_fill``."""
    if side not in (-1, 1):
        raise ExecLabError(f"side must be +/-1, got {side!r}")
    pf = parse_decimal(fill_px, name="fill_px")
    mf = parse_decimal(mid_future, name="mid_future")
    if pf <= ZERO or mf <= ZERO:
        raise ExecLabError("fill_px and mid_future must be strictly positive")
    return BPS_SCALE * Decimal(side) * (mf - pf) / pf


@exact_decimal
def compute_adverse_selection_bps(side: int, fill_px: Decimal, mid_future: Decimal) -> Decimal:
    """Spec 3.3: ``AS_h = -1e4 * d * (Mid_{fill+h} - P_fill) / P_fill``.

    Diagnostic ONLY — NEVER subtracted a second time from realized PnL.
    """
    return -compute_signed_markout_bps(side, fill_px, mid_future)


@exact_decimal
def build_markout_event(
    *,
    fill_id: str,
    fill_ns: int,
    fill_px: Decimal,
    side: int,
    horizon_ms: int,
    source: str,
    observation_ns: int | None = None,
    mid_px: Decimal | None = None,
    mark_px: Decimal | None = None,
) -> MarkoutEvent:
    """Construct a Spec 3.2/3.3 ``MarkoutEvent`` enforcing staleness and non-interpolation."""
    validate_utc_ns(fill_ns, name="fill_ns")
    if horizon_ms not in MARKOUT_HORIZONS_MS:
        raise ExecLabError(f"Unsupported horizon_ms: {horizon_ms!r}")
    target_ns = fill_ns + horizon_ms * NS_PER_MS

    # 5m bars cannot support sub-bar horizons (< 300_000 ms): keep None, NEVER interpolate.
    if source == "BAR_5M" and horizon_ms < 300_000:
        return MarkoutEvent(
            fill_id=fill_id,
            horizon_ms=horizon_ms,
            target_ns=target_ns,
            observation_ns=None,
            mid_px=None,
            mark_px=None,
            signed_markout_bps=None,
            adverse_selection_bps=None,
            source="BAR_5M",
            observation_age_ms=None,
            valid=False,
        )

    if observation_ns is None or mid_px is None:
        return MarkoutEvent(
            fill_id=fill_id,
            horizon_ms=horizon_ms,
            target_ns=target_ns,
            observation_ns=observation_ns,
            mid_px=None,
            mark_px=mark_px,
            signed_markout_bps=None,
            adverse_selection_bps=None,
            source=source,
            observation_age_ms=None,
            valid=False,
        )

    validate_utc_ns(observation_ns, name="observation_ns")
    mid_d = parse_decimal(mid_px, name="mid_px")
    mark_d = None if mark_px is None else parse_decimal(mark_px, name="mark_px")
    age_ms = abs(target_ns - observation_ns) // NS_PER_MS

    if source == "TICK_QUOTE" and age_ms > MARKOUT_MAX_TICK_STALENESS_MS:
        return MarkoutEvent(
            fill_id=fill_id,
            horizon_ms=horizon_ms,
            target_ns=target_ns,
            observation_ns=observation_ns,
            mid_px=mid_d,
            mark_px=mark_d,
            signed_markout_bps=None,
            adverse_selection_bps=None,
            source=source,
            observation_age_ms=age_ms,
            valid=False,
        )

    signed_mo = compute_signed_markout_bps(side, fill_px, mid_d)
    as_bps = -signed_mo
    return MarkoutEvent(
        fill_id=fill_id,
        horizon_ms=horizon_ms,
        target_ns=target_ns,
        observation_ns=observation_ns,
        mid_px=mid_d,
        mark_px=mark_d,
        signed_markout_bps=signed_mo,
        adverse_selection_bps=as_bps,
        source=source,
        observation_age_ms=age_ms,
        valid=True,
    )


@dataclass(frozen=True, slots=True)
class MakerOrderOutcome:
    """Outcome summary for one post-only order used in Spec 3.3 Maker Fill Rate math."""

    requested_qty: Decimal
    maker_filled_qty: Decimal
    reference_px: Decimal
    rejected_post_only: bool = False
    timed_out_to_fallback: bool = False

    def __post_init__(self) -> None:
        rq = parse_decimal(self.requested_qty, name="requested_qty")
        mq = parse_decimal(self.maker_filled_qty, name="maker_filled_qty")
        rp = parse_decimal(self.reference_px, name="reference_px")
        if rq <= ZERO or mq < ZERO or mq > rq or rp <= ZERO:
            raise ExecLabError(
                f"Invalid MakerOrderOutcome: requested={rq}, maker_filled={mq}, ref={rp}"
            )
        object.__setattr__(self, "requested_qty", rq)
        object.__setattr__(self, "maker_filled_qty", mq)
        object.__setattr__(self, "reference_px", rp)


@dataclass(frozen=True, slots=True)
class MakerFillMetrics:
    """Spec 3.3 Maker Fill Rate decomposition across count, quantity, and notional weights."""

    total_post_only_orders: int
    count_full_fill_rate: Decimal
    qty_weighted_maker_fill_rate: Decimal
    notional_weighted_maker_fill_rate: Decimal
    reject_rate: Decimal
    partial_fill_rate: Decimal
    timeout_fallback_rate: Decimal

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@exact_decimal
def compute_maker_fill_metrics(outcomes: Sequence[MakerOrderOutcome]) -> MakerFillMetrics:
    """Compute count, quantity-weighted, notional-weighted maker fill, reject, partial & fallback."""
    n = len(outcomes)
    if n == 0:
        return MakerFillMetrics(0, ZERO, ZERO, ZERO, ZERO, ZERO, ZERO)
    n_dec = Decimal(n)
    full_count = sum(1 for o in outcomes if o.maker_filled_qty == o.requested_qty)
    reject_count = sum(1 for o in outcomes if o.rejected_post_only)
    partial_count = sum(1 for o in outcomes if ZERO < o.maker_filled_qty < o.requested_qty)
    timeout_count = sum(1 for o in outcomes if o.timed_out_to_fallback)
    sum_req_qty = sum((o.requested_qty for o in outcomes), ZERO)
    sum_maker_qty = sum((o.maker_filled_qty for o in outcomes), ZERO)
    sum_req_notional = sum((o.requested_qty * o.reference_px for o in outcomes), ZERO)
    sum_maker_notional = sum((o.maker_filled_qty * o.reference_px for o in outcomes), ZERO)

    return MakerFillMetrics(
        total_post_only_orders=n,
        count_full_fill_rate=Decimal(full_count) / n_dec,
        qty_weighted_maker_fill_rate=sum_maker_qty / sum_req_qty,
        notional_weighted_maker_fill_rate=sum_maker_notional / sum_req_notional,
        reject_rate=Decimal(reject_count) / n_dec,
        partial_fill_rate=Decimal(partial_count) / n_dec,
        timeout_fallback_rate=Decimal(timeout_count) / n_dec,
    )


@dataclass(frozen=True, slots=True)
class TimeoutFallbackLeg:
    """Single taker fallback leg after post-only TTL timeout."""

    qty_fb: Decimal
    side: int
    fill_px_fb: Decimal
    reference_px_0: Decimal
    fee_fb_usdt: Decimal

    def __post_init__(self) -> None:
        if self.side not in (-1, 1):
            raise ExecLabError(f"side must be +/-1, got {self.side!r}")
        for attr in ("qty_fb", "fill_px_fb", "reference_px_0", "fee_fb_usdt"):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        if self.qty_fb < ZERO or self.fill_px_fb <= ZERO or self.reference_px_0 <= ZERO:
            raise ExecLabError("Invalid TimeoutFallbackLeg values")


@exact_decimal
def compute_timeout_cost_bps(
    fallback_legs: Sequence[TimeoutFallbackLeg],
    total_requested_notional: Decimal,
) -> Decimal:
    """Spec 3.3: ``1e4 * (sum(Q_fb * d * (P_fb - P_0)) + Fee_fb) / sum(Q_req * P_0)``."""
    denom = parse_decimal(total_requested_notional, name="total_requested_notional")
    if denom <= ZERO:
        raise ExecLabError("total_requested_notional must be strictly positive")
    total_cost = ZERO
    for leg in fallback_legs:
        price_cost = leg.qty_fb * Decimal(leg.side) * (leg.fill_px_fb - leg.reference_px_0)
        total_cost += price_cost + leg.fee_fb_usdt
    return BPS_SCALE * total_cost / denom


@exact_decimal
def compute_protective_gap_bps(
    exit_side: int,
    p_actual: Decimal,
    p_shadow: Decimal,
) -> Decimal:
    """Spec 3.3: ``Protective Gap = 1e4 * d * (P_actual - P_shadow) / P_shadow`` (``+`` = cost).

    Here ``d = exit_side`` (``-1`` when selling to close a long; ``+1`` when buying to cover a short)
    so adverse price gaps beyond the shadow stop fill report positive bps cost.
    """
    if exit_side not in (-1, 1):
        raise ExecLabError(f"exit_side must be +/-1, got {exit_side!r}")
    pa = parse_decimal(p_actual, name="p_actual")
    ps = parse_decimal(p_shadow, name="p_shadow")
    if pa <= ZERO or ps <= ZERO:
        raise ExecLabError("p_actual and p_shadow must be strictly positive")
    return BPS_SCALE * Decimal(exit_side) * (pa - ps) / ps


@dataclass(frozen=True, slots=True)
class PairedPnLDecomposition:
    """Single-counted PnL decomposition for one sink on a ``pair_id`` (Spec 3.3).

    ``gross_price_pnl_usdt`` embeds actual entry/exit prices (slippage, spread, impact,
    unfilled/partial/residual/waiting PnL, and protective gap) exactly once.
    ``adverse_selection_diagnostic_bps`` is stored for diagnostics ONLY and NEVER subtracted
    a second time from ``net_pnl_usdt``.
    """

    pair_id: str
    sink: str
    gross_price_pnl_usdt: Decimal
    fees_usdt: Decimal
    funding_usdt: Decimal
    adverse_selection_diagnostic_bps: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.pair_id or not self.sink:
            raise ExecLabError("pair_id and sink must be non-empty")
        for attr in ("gross_price_pnl_usdt", "fees_usdt", "funding_usdt"):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        object.__setattr__(
            self,
            "adverse_selection_diagnostic_bps",
            _opt_dec(self.adverse_selection_diagnostic_bps, "adverse_selection_diagnostic_bps"),
        )

    @property
    @exact_decimal
    def net_pnl_usdt(self) -> Decimal:
        """Exact net PnL with each cost counted once (never double-counting adverse selection)."""
        return self.gross_price_pnl_usdt - self.fees_usdt + self.funding_usdt


@dataclass(frozen=True, slots=True)
class ExecutionLiftResult:
    """Spec 3.3: ``ExecutionLift = PnL_observed - PnL_shadow`` on identical ``pair_id``."""

    pair_id: str
    observed_net_pnl_usdt: Decimal
    shadow_net_pnl_usdt: Decimal
    execution_lift_usdt: Decimal
    delta_gross_price_pnl_usdt: Decimal
    delta_fees_usdt: Decimal
    delta_funding_usdt: Decimal
    adverse_selection_diagnostic_bps: Decimal | None
    double_count_guard_passed: bool

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@exact_decimal
def compute_execution_lift(
    observed: PairedPnLDecomposition,
    shadow: PairedPnLDecomposition,
) -> ExecutionLiftResult:
    """Compute exact single-counted ``ExecutionLift = PnL_observed - PnL_shadow``."""
    if observed.pair_id != shadow.pair_id:
        raise ExecLabError(
            f"ExecutionLift requires identical pair_id, got {observed.pair_id!r} != {shadow.pair_id!r}"
        )
    obs_net = observed.net_pnl_usdt
    shd_net = shadow.net_pnl_usdt
    lift = obs_net - shd_net
    d_gross = observed.gross_price_pnl_usdt - shadow.gross_price_pnl_usdt
    d_fees = observed.fees_usdt - shadow.fees_usdt
    d_fund = observed.funding_usdt - shadow.funding_usdt
    reconciled = (d_gross - d_fees + d_fund) == lift
    return ExecutionLiftResult(
        pair_id=observed.pair_id,
        observed_net_pnl_usdt=obs_net,
        shadow_net_pnl_usdt=shd_net,
        execution_lift_usdt=lift,
        delta_gross_price_pnl_usdt=d_gross,
        delta_fees_usdt=d_fees,
        delta_funding_usdt=d_fund,
        adverse_selection_diagnostic_bps=observed.adverse_selection_diagnostic_bps,
        double_count_guard_passed=reconciled,
    )


# ---------------------------------------------------------------------------
# Append-Only Event Ledger (In-Memory + JSONL Persistence + Lineage Audit)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RiskStateEvent:
    """Durable risk-lock, sticky-halt, rollover, disconnect, and external-cashflow event (P0-03/04)."""

    event_id: str
    event_ns: int
    event_kind: str
    lock_name: str | None = None
    reason: str = ""
    detail: str = ""
    amount: Decimal = ZERO
    day_start_nav: Decimal | None = None
    external_cashflows_total: Decimal | None = None
    external_cashflows_today: Decimal | None = None
    local_monotonic_ns: int | None = None
    processing_ns: int | None = None
    utc_day: int | None = None
    connection_epoch: int | None = None
    cashflow_id: str | None = None

    def __post_init__(self) -> None:
        if not self.event_id or not self.event_kind:
            raise ExecLabError("RiskStateEvent event_id and event_kind must be non-empty")
        validate_utc_ns(self.event_ns, name="event_ns")
        object.__setattr__(self, "amount", parse_decimal(self.amount, name="amount"))
        for attr in ("day_start_nav", "external_cashflows_total", "external_cashflows_today"):
            object.__setattr__(self, attr, _opt_dec(getattr(self, attr), attr))
        for attr in ("local_monotonic_ns", "processing_ns"):
            object.__setattr__(self, attr, _opt_ns(getattr(self, attr), attr))
        if self.utc_day is not None and (type(self.utc_day) is not int or self.utc_day < 0):
            raise ExecLabError(
                f"RiskStateEvent utc_day must be non-negative int, got {self.utc_day!r}"
            )
        if self.connection_epoch is not None and (
            type(self.connection_epoch) is not int or self.connection_epoch < 0
        ):
            raise ExecLabError(
                f"RiskStateEvent connection_epoch must be non-negative int, got {self.connection_epoch!r}"
            )
        if self.cashflow_id is not None and (
            not isinstance(self.cashflow_id, str) or not self.cashflow_id
        ):
            raise ExecLabError("RiskStateEvent cashflow_id must be non-empty str when provided")


@dataclass(frozen=True, slots=True)
class LedgerAccountingSnapshot:
    """Independently reconstructed accounting state from immutable ledger events (P0-01)."""

    initial_cash: Decimal
    external_cashflows_total: Decimal
    reconstructed_cash: Decimal
    signed_trade_cashflow: Decimal
    total_fees_usdt: Decimal
    total_funding_usdt: Decimal
    positions: dict[str, Decimal]
    order_filled_qty: dict[str, Decimal]
    fill_count: int
    funding_count: int
    orphan_fill_count: int

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@dataclass(frozen=True, slots=True)
class LineageAuditReport:
    """Verification report for full ``signal_id -> intent_id -> order_id -> fill_id`` lineage."""

    intent_count: int
    order_event_count: int
    fill_count: int
    markout_count: int
    funding_count: int
    reconciliation_count: int
    orphan_order_events: int
    orphan_fill_events: int
    orphan_markout_events: int
    duplicate_fill_ids: int
    non_monotonic_order_seqs: int
    lineage_complete: bool
    ledger_sha256: str

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


_EVENT_CLASSES: dict[str, type[Any]] = {
    "intent_events": IntentEvent,
    "order_events": OrderEvent,
    "fill_events": FillEvent,
    "markout_events": MarkoutEvent,
    "funding_events": FundingEvent,
    "reconciliation_events": ReconciliationEvent,
}

_ALL_PERSISTED_EVENT_CLASSES: dict[str, type[Any]] = {
    **_EVENT_CLASSES,
    "risk_state_events": RiskStateEvent,
}


class ExecutionEventLedger:
    """Append-only event ledger for all 6 Spec 3.2 telemetry streams with JSONL durability."""

    def __init__(self, *, jsonl_path: Path | None = None) -> None:
        self._jsonl_path: Path | None = jsonl_path
        self._intent_events: list[IntentEvent] = []
        self._order_events: list[OrderEvent] = []
        self._fill_events: list[FillEvent] = []
        self._markout_events: list[MarkoutEvent] = []
        self._funding_events: list[FundingEvent] = []
        self._reconciliation_events: list[ReconciliationEvent] = []
        self._risk_state_events: list[RiskStateEvent] = []

        self._intents_by_id: dict[str, IntentEvent] = {}
        self._seen_fill_ids: set[str] = set()
        self._seen_settlement_ids: set[str] = set()
        self._seen_cashflow_ids: set[str] = set()
        self._last_order_seq: dict[str, int] = {}
        self._append_timeline: list[tuple[str, int | None, int | None]] = []
        self._discarded_torn_records: int = 0
        self._persistence_uncertain: bool = False
        self._persistence_error: str | None = None

        if self._jsonl_path is not None:
            self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def processing_streams(self) -> tuple[str, ...]:
        """Cross-stream append order for persistence and EXEC-08 replay."""
        return tuple(stream for stream, _, _ in self._append_timeline)

    @property
    def intent_events(self) -> tuple[IntentEvent, ...]:
        return tuple(self._intent_events)

    @property
    def order_events(self) -> tuple[OrderEvent, ...]:
        return tuple(self._order_events)

    @property
    def fill_events(self) -> tuple[FillEvent, ...]:
        return tuple(self._fill_events)

    @property
    def markout_events(self) -> tuple[MarkoutEvent, ...]:
        return tuple(self._markout_events)

    @property
    def funding_events(self) -> tuple[FundingEvent, ...]:
        return tuple(self._funding_events)

    @property
    def reconciliation_events(self) -> tuple[ReconciliationEvent, ...]:
        return tuple(self._reconciliation_events)

    @property
    def risk_state_events(self) -> tuple[RiskStateEvent, ...]:
        return tuple(self._risk_state_events)

    @property
    def seen_fill_ids(self) -> frozenset[str]:
        return frozenset(self._seen_fill_ids)

    @property
    def seen_cashflow_ids(self) -> frozenset[str]:
        return frozenset(self._seen_cashflow_ids)

    @property
    def discarded_torn_records(self) -> int:
        return self._discarded_torn_records

    @property
    def persistence_uncertain(self) -> bool:
        return self._persistence_uncertain

    @property
    def persistence_error(self) -> str | None:
        return self._persistence_error

    def _fsync_fh(self, fh: Any) -> None:
        fh.flush()
        if hasattr(fh, "fileno"):
            os.fsync(fh.fileno())

    def _write_and_sync_payload(self, payload: str) -> None:
        if self._jsonl_path is None:
            return
        if self._persistence_uncertain:
            raise OSError(
                f"P0-01: Ledger persistence uncertain; refusing further writes ({self._persistence_error})"
            )
        pre_size = self._jsonl_path.stat().st_size if self._jsonl_path.exists() else 0
        fsync_started = False
        try:
            with self._jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(payload)
                fsync_started = True
                self._fsync_fh(fh)
        except Exception as write_exc:
            rollback_error: BaseException | None = None
            if self._jsonl_path.exists():
                try:
                    with self._jsonl_path.open("r+b") as fh:
                        fh.truncate(pre_size)
                        self._fsync_fh(fh)
                except OSError as rb_exc:
                    rollback_error = rb_exc
            if fsync_started or rollback_error is not None:
                self._persistence_uncertain = True
                detail = f"{type(write_exc).__name__}: {write_exc}"
                if rollback_error is not None:
                    detail += (
                        f"; rollback_failed={type(rollback_error).__name__}: {rollback_error}"
                    )
                self._persistence_error = detail
            raise

    def _persist(self, stream: str, event: Any) -> None:
        if self._jsonl_path is None:
            return
        line = canonical_json({"event_stream": stream, "payload": event}) + "\n"
        self._write_and_sync_payload(line)

    def _persist_batch(self, records: Sequence[tuple[str, Any]]) -> None:
        if self._jsonl_path is None or not records:
            return
        if len(records) == 1:
            stream, ev = records[0]
            self._persist(stream, ev)
            return
        tx_body = [{"event_stream": stream, "payload": ev} for stream, ev in records]
        tx_id = sha256_canonical(tx_body)[:24]
        tx_size = len(records)
        payload = "".join(
            canonical_json(
                {
                    "event_stream": stream,
                    "payload": ev,
                    "tx_id": tx_id,
                    "tx_index": idx,
                    "tx_size": tx_size,
                    "tx_commit": (idx == tx_size - 1),
                }
            )
            + "\n"
            for idx, (stream, ev) in enumerate(records)
        )
        self._write_and_sync_payload(payload)

    def _record_timeline(
        self,
        stream: str,
        *,
        receive_ns: int | None,
        processing_ns: int | None,
    ) -> None:
        self._append_timeline.append((stream, receive_ns, processing_ns))

    def append_intent(self, event: IntentEvent) -> None:
        if not isinstance(event, IntentEvent):
            raise ExecLabError("Expected IntentEvent")
        if event.intent_id in self._intents_by_id:
            raise ExecLabError(f"Duplicate intent_id in append-only ledger: {event.intent_id}")
        self._persist("intent_events", event)
        self._intent_events.append(event)
        self._intents_by_id[event.intent_id] = event

    def append_order(self, event: OrderEvent) -> None:
        if not isinstance(event, OrderEvent):
            raise ExecLabError("Expected OrderEvent")
        prev_seq = self._last_order_seq.get(event.client_order_id, -1)
        if event.event_seq <= prev_seq:
            raise ExecLabError(
                f"Non-monotonic event_seq for {event.client_order_id}: "
                f"{event.event_seq} <= {prev_seq}"
            )
        self._persist("order_events", event)
        self._last_order_seq[event.client_order_id] = event.event_seq
        self._order_events.append(event)
        proc = event.processing_ns if event.processing_ns is not None else event.local_utc_ns
        self._record_timeline("order_events", receive_ns=event.receive_ns, processing_ns=proc)

    def append_admission_transaction(
        self,
        *,
        intent_event: IntentEvent,
        order_events: Sequence[OrderEvent],
    ) -> None:
        """Atomically persist admitted ``IntentEvent`` and initial ``OrderEvent`` transitions."""
        if not isinstance(intent_event, IntentEvent):
            raise ExecLabError("Expected IntentEvent")
        if intent_event.intent_id in self._intents_by_id:
            raise ExecLabError(
                f"Duplicate intent_id in append-only ledger: {intent_event.intent_id}"
            )
        sim_seq = dict(self._last_order_seq)
        for oe in order_events:
            if not isinstance(oe, OrderEvent):
                raise ExecLabError("Expected OrderEvent")
            prev = sim_seq.get(oe.client_order_id, -1)
            if oe.event_seq <= prev:
                raise ExecLabError(
                    f"Non-monotonic event_seq for {oe.client_order_id}: {oe.event_seq} <= {prev}"
                )
            sim_seq[oe.client_order_id] = oe.event_seq

        batch: list[tuple[str, Any]] = [("intent_events", intent_event)]
        batch.extend(("order_events", oe) for oe in order_events)
        self._persist_batch(batch)

        self._intent_events.append(intent_event)
        self._intents_by_id[intent_event.intent_id] = intent_event
        for oe in order_events:
            self._last_order_seq[oe.client_order_id] = oe.event_seq
            self._order_events.append(oe)
            proc = oe.processing_ns if oe.processing_ns is not None else oe.local_utc_ns
            self._record_timeline("order_events", receive_ns=oe.receive_ns, processing_ns=proc)

    def append_fill(self, event: FillEvent) -> bool:
        """Append ``FillEvent`` idempotently (EXEC-03: returns False if ``fill_id`` already seen)."""
        if not isinstance(event, FillEvent):
            raise ExecLabError("Expected FillEvent")
        if event.fill_id in self._seen_fill_ids:
            return False
        self._persist("fill_events", event)
        self._seen_fill_ids.add(event.fill_id)
        self._fill_events.append(event)
        proc = event.processing_ns if event.processing_ns is not None else event.fill_ns
        self._record_timeline("fill_events", receive_ns=event.receive_ns, processing_ns=proc)
        return True

    def append_fill_transaction(
        self,
        *,
        order_events: Sequence[OrderEvent],
        fill_event: FillEvent,
    ) -> bool:
        """Atomically persist order state transition(s) and ``FillEvent`` together (P0-01)."""
        if not isinstance(fill_event, FillEvent):
            raise ExecLabError("Expected FillEvent")
        if fill_event.fill_id in self._seen_fill_ids:
            return False
        sim_seq = dict(self._last_order_seq)
        for oe in order_events:
            if not isinstance(oe, OrderEvent):
                raise ExecLabError("Expected OrderEvent")
            prev = sim_seq.get(oe.client_order_id, -1)
            if oe.event_seq <= prev:
                raise ExecLabError(
                    f"Non-monotonic event_seq for {oe.client_order_id}: {oe.event_seq} <= {prev}"
                )
            sim_seq[oe.client_order_id] = oe.event_seq

        batch: list[tuple[str, Any]] = [("order_events", oe) for oe in order_events]
        batch.append(("fill_events", fill_event))
        self._persist_batch(batch)

        for oe in order_events:
            self._last_order_seq[oe.client_order_id] = oe.event_seq
            self._order_events.append(oe)
            proc = oe.processing_ns if oe.processing_ns is not None else oe.local_utc_ns
            self._record_timeline("order_events", receive_ns=oe.receive_ns, processing_ns=proc)
        self._seen_fill_ids.add(fill_event.fill_id)
        self._fill_events.append(fill_event)
        f_proc = (
            fill_event.processing_ns if fill_event.processing_ns is not None else fill_event.fill_ns
        )
        self._record_timeline("fill_events", receive_ns=fill_event.receive_ns, processing_ns=f_proc)
        return True

    def append_markout(self, event: MarkoutEvent) -> None:
        if not isinstance(event, MarkoutEvent):
            raise ExecLabError("Expected MarkoutEvent")
        self._persist("markout_events", event)
        self._markout_events.append(event)

    def append_funding(self, event: FundingEvent) -> bool:
        """Append ``FundingEvent`` idempotently by ``settlement_id``."""
        if not isinstance(event, FundingEvent):
            raise ExecLabError("Expected FundingEvent")
        if event.settlement_id in self._seen_settlement_ids:
            return False
        self._persist("funding_events", event)
        self._seen_settlement_ids.add(event.settlement_id)
        self._funding_events.append(event)
        return True

    def append_reconciliation(self, event: ReconciliationEvent) -> None:
        if not isinstance(event, ReconciliationEvent):
            raise ExecLabError("Expected ReconciliationEvent")
        self._persist("reconciliation_events", event)
        self._reconciliation_events.append(event)

    def append_risk_state(self, event: RiskStateEvent) -> bool:
        if not isinstance(event, RiskStateEvent):
            raise ExecLabError("Expected RiskStateEvent")
        if (
            event.event_kind == "EXTERNAL_CASHFLOW"
            and event.cashflow_id is not None
            and event.cashflow_id in self._seen_cashflow_ids
        ):
            return False
        self._persist("risk_state_events", event)
        if event.event_kind == "EXTERNAL_CASHFLOW" and event.cashflow_id is not None:
            self._seen_cashflow_ids.add(event.cashflow_id)
        self._risk_state_events.append(event)
        r_proc = event.processing_ns if event.processing_ns is not None else event.event_ns
        self._record_timeline("risk_state_events", receive_ns=None, processing_ns=r_proc)
        return True

    def append_risk_state_transaction(self, events: Sequence[RiskStateEvent]) -> None:
        """Atomically persist one or more ``RiskStateEvent`` records together."""
        if not events:
            return
        to_persist: list[RiskStateEvent] = []
        sim_cf_ids = set(self._seen_cashflow_ids)
        for ev in events:
            if not isinstance(ev, RiskStateEvent):
                raise ExecLabError("Expected RiskStateEvent")
            if ev.event_kind == "EXTERNAL_CASHFLOW" and ev.cashflow_id is not None:
                if ev.cashflow_id in sim_cf_ids:
                    continue
                sim_cf_ids.add(ev.cashflow_id)
            to_persist.append(ev)
        if not to_persist:
            return
        self._persist_batch([("risk_state_events", ev) for ev in to_persist])
        for ev in to_persist:
            if ev.event_kind == "EXTERNAL_CASHFLOW" and ev.cashflow_id is not None:
                self._seen_cashflow_ids.add(ev.cashflow_id)
            self._risk_state_events.append(ev)
            r_proc = ev.processing_ns if ev.processing_ns is not None else ev.event_ns
            self._record_timeline("risk_state_events", receive_ns=None, processing_ns=r_proc)

    def append_disconnect_transaction(
        self,
        *,
        risk_event: RiskStateEvent,
        order_events: Sequence[OrderEvent] = (),
    ) -> None:
        """Atomically persist DISCONNECT risk event and in-flight SUBMIT_UNKNOWN escalations (P0-04)."""
        if not isinstance(risk_event, RiskStateEvent):
            raise ExecLabError("Expected RiskStateEvent")
        sim_seq = dict(self._last_order_seq)
        for oe in order_events:
            if not isinstance(oe, OrderEvent):
                raise ExecLabError("Expected OrderEvent")
            prev = sim_seq.get(oe.client_order_id, -1)
            if oe.event_seq <= prev:
                raise ExecLabError(
                    f"Non-monotonic event_seq for {oe.client_order_id}: {oe.event_seq} <= {prev}"
                )
            sim_seq[oe.client_order_id] = oe.event_seq

        batch: list[tuple[str, Any]] = [("risk_state_events", risk_event)]
        batch.extend(("order_events", oe) for oe in order_events)
        self._persist_batch(batch)

        self._risk_state_events.append(risk_event)
        r_proc = (
            risk_event.processing_ns if risk_event.processing_ns is not None else risk_event.event_ns
        )
        self._record_timeline("risk_state_events", receive_ns=None, processing_ns=r_proc)
        for oe in order_events:
            self._last_order_seq[oe.client_order_id] = oe.event_seq
            self._order_events.append(oe)
            o_proc = oe.processing_ns if oe.processing_ns is not None else oe.local_utc_ns
            self._record_timeline("order_events", receive_ns=oe.receive_ns, processing_ns=o_proc)

    def get_intent(self, intent_id: str) -> IntentEvent | None:
        return self._intents_by_id.get(intent_id)

    def next_order_event_seq(self, client_order_id: str) -> int:
        return self._last_order_seq.get(client_order_id, -1) + 1

    def digest(self) -> str:
        """Deterministic SHA-256 over all append-only streams."""
        payload: dict[str, Any] = {
            "intent_events": self._intent_events,
            "order_events": self._order_events,
            "fill_events": self._fill_events,
            "markout_events": self._markout_events,
            "funding_events": self._funding_events,
            "reconciliation_events": self._reconciliation_events,
        }
        if self._risk_state_events:
            payload["risk_state_events"] = self._risk_state_events
        return sha256_canonical(payload)

    @exact_decimal
    def reconstruct_accounting(
        self,
        initial_cash: Decimal,
        *,
        external_cashflows_total: Decimal | None = None,
    ) -> LedgerAccountingSnapshot:
        """Independently reconstruct cash, fees, funding, positions & order fills from immutable events."""
        init_c = parse_decimal(initial_cash, name="initial_cash")
        if external_cashflows_total is not None:
            ext_total = parse_decimal(external_cashflows_total, name="external_cashflows_total")
        else:
            ext_total = ZERO
            seen_cf_ids: set[str] = set()
            for ev in self._risk_state_events:
                if ev.event_kind != "EXTERNAL_CASHFLOW":
                    continue
                if ev.cashflow_id is not None:
                    if ev.cashflow_id in seen_cf_ids:
                        continue
                    seen_cf_ids.add(ev.cashflow_id)
                ext_total += ev.amount

        signed_trade_cashflow = ZERO
        total_fees = ZERO
        total_funding = ZERO
        positions: dict[str, Decimal] = {}
        order_filled_qty: dict[str, Decimal] = {}
        orphan_fills = 0

        for fe in self._fill_events:
            intent = self._intents_by_id.get(fe.intent_id)
            if intent is None:
                orphan_fills += 1
                continue
            signed_delta = Decimal(intent.side) * fe.fill_qty
            positions[intent.symbol] = positions.get(intent.symbol, ZERO) + signed_delta
            signed_trade_cashflow -= signed_delta * fe.fill_px
            total_fees += fe.fee_usdt
            order_filled_qty[fe.client_order_id] = (
                order_filled_qty.get(fe.client_order_id, ZERO) + fe.fill_qty
            )

        for fun in self._funding_events:
            total_funding += fun.observed_funding

        reconstructed_cash = init_c + ext_total + signed_trade_cashflow - total_fees + total_funding
        non_zero_positions = {sym: qty for sym, qty in sorted(positions.items()) if qty != ZERO}
        return LedgerAccountingSnapshot(
            initial_cash=init_c,
            external_cashflows_total=ext_total,
            reconstructed_cash=reconstructed_cash,
            signed_trade_cashflow=signed_trade_cashflow,
            total_fees_usdt=total_fees,
            total_funding_usdt=total_funding,
            positions=non_zero_positions,
            order_filled_qty=order_filled_qty,
            fill_count=len(self._fill_events),
            funding_count=len(self._funding_events),
            orphan_fill_count=orphan_fills,
        )

    def verify_event_ordering(self) -> dict[str, Any]:
        """Verify monotonic local processing, receive <= processing, and cross-stream append order (P1-02)."""
        non_mono_local_mono = 0
        non_mono_order_proc = 0
        order_proc_before_recv = 0
        prev_mono: int | None = None
        prev_proc: int | None = None
        for oe in self._order_events:
            if prev_mono is not None and oe.local_monotonic_ns <= prev_mono:
                non_mono_local_mono += 1
            prev_mono = oe.local_monotonic_ns
            proc = oe.processing_ns if oe.processing_ns is not None else oe.local_utc_ns
            if oe.receive_ns is not None and proc < oe.receive_ns:
                order_proc_before_recv += 1
            if prev_proc is not None and proc < prev_proc:
                non_mono_order_proc += 1
            prev_proc = proc

        non_mono_fill_proc = 0
        fill_proc_before_recv = 0
        out_of_order_exchange_fills = 0
        prev_fill_proc: int | None = None
        prev_fill_exch: int | None = None
        for fe in self._fill_events:
            f_proc = fe.processing_ns if fe.processing_ns is not None else fe.fill_ns
            if fe.receive_ns is not None and f_proc < fe.receive_ns:
                fill_proc_before_recv += 1
            if prev_fill_proc is not None and f_proc < prev_fill_proc:
                non_mono_fill_proc += 1
            prev_fill_proc = f_proc
            f_exch = fe.exchange_event_ns if fe.exchange_event_ns is not None else fe.fill_ns
            if prev_fill_exch is not None and f_exch < prev_fill_exch:
                out_of_order_exchange_fills += 1
            prev_fill_exch = f_exch

        non_mono_cross_stream_proc = 0
        cross_stream_proc_before_recv = 0
        prev_cross_proc: int | None = None
        for _stream, recv_ns, proc_ns in self._append_timeline:
            if recv_ns is not None and proc_ns is not None and proc_ns < recv_ns:
                cross_stream_proc_before_recv += 1
            if proc_ns is not None:
                if prev_cross_proc is not None and proc_ns < prev_cross_proc:
                    non_mono_cross_stream_proc += 1
                prev_cross_proc = proc_ns

        receive_le_processing_ok = (
            order_proc_before_recv == 0
            and fill_proc_before_recv == 0
            and cross_stream_proc_before_recv == 0
        )

        return {
            "order_event_count": len(self._order_events),
            "fill_event_count": len(self._fill_events),
            "non_monotonic_local_monotonic_ns": non_mono_local_mono,
            "non_monotonic_order_processing_ns": non_mono_order_proc,
            "non_monotonic_fill_processing_ns": non_mono_fill_proc,
            "non_monotonic_cross_stream_processing_ns": non_mono_cross_stream_proc,
            "order_processing_before_receive": order_proc_before_recv,
            "fill_processing_before_receive": fill_proc_before_recv,
            "receive_le_processing_ok": receive_le_processing_ok,
            "out_of_order_exchange_fills_observed": out_of_order_exchange_fills,
            "local_processing_monotonic": (
                non_mono_local_mono == 0
                and non_mono_order_proc == 0
                and non_mono_fill_proc == 0
                and non_mono_cross_stream_proc == 0
                and receive_le_processing_ok
            ),
        }

    def verify_lineage(self) -> LineageAuditReport:
        """Verify 100% lineage reconstruction across all 6 streams."""
        intent_ids = set(self._intents_by_id)
        order_ids_by_intent: dict[str, set[str]] = {}
        seen_coids: set[str] = set()
        orphan_orders = 0
        non_mono = 0
        seq_tracker: dict[str, int] = {}

        for oe in self._order_events:
            if oe.intent_id not in intent_ids:
                orphan_orders += 1
            order_ids_by_intent.setdefault(oe.intent_id, set()).add(oe.client_order_id)
            seen_coids.add(oe.client_order_id)
            prev = seq_tracker.get(oe.client_order_id, -1)
            if oe.event_seq <= prev:
                non_mono += 1
            seq_tracker[oe.client_order_id] = oe.event_seq

        orphan_fills = 0
        dup_fills = 0
        fill_ids: set[str] = set()
        for fe in self._fill_events:
            if fe.fill_id in fill_ids:
                dup_fills += 1
            fill_ids.add(fe.fill_id)
            if fe.intent_id not in intent_ids or fe.client_order_id not in seen_coids:
                orphan_fills += 1
            else:
                intent = self._intents_by_id[fe.intent_id]
                if intent.pair_id != fe.pair_id:
                    orphan_fills += 1

        orphan_markouts = sum(1 for me in self._markout_events if me.fill_id not in fill_ids)

        complete = (
            orphan_orders == 0
            and orphan_fills == 0
            and orphan_markouts == 0
            and dup_fills == 0
            and non_mono == 0
        )
        return LineageAuditReport(
            intent_count=len(self._intent_events),
            order_event_count=len(self._order_events),
            fill_count=len(self._fill_events),
            markout_count=len(self._markout_events),
            funding_count=len(self._funding_events),
            reconciliation_count=len(self._reconciliation_events),
            orphan_order_events=orphan_orders,
            orphan_fill_events=orphan_fills,
            orphan_markout_events=orphan_markouts,
            duplicate_fill_ids=dup_fills,
            non_monotonic_order_seqs=non_mono,
            lineage_complete=complete,
            ledger_sha256=self.digest(),
        )

    def _append_parsed(self, stream: str, event: Any) -> None:
        if stream == "intent_events":
            self.append_intent(event)
        elif stream == "order_events":
            self.append_order(event)
        elif stream == "fill_events":
            self.append_fill(event)
        elif stream == "markout_events":
            self.append_markout(event)
        elif stream == "funding_events":
            self.append_funding(event)
        elif stream == "reconciliation_events":
            self.append_reconciliation(event)
        elif stream == "risk_state_events":
            self.append_risk_state(event)
        else:
            raise ExecLabError(f"Unknown event_stream in JSONL: {stream!r}")

    @classmethod
    def from_jsonl(cls, jsonl_path: Path) -> ExecutionEventLedger:
        """Crash-safe reload of an append-only ledger from JSONL (P0-01 / EXEC-08).

        Framed multi-record transactions (``tx_id``, ``tx_index``, ``tx_size``, ``tx_commit``) are
        applied atomically strictly once when committed, or discarded cleanly when truncated/torn.
        Short/partial final lines without a complete JSON record + newline are discarded and the
        uncommitted tail is truncated back to the last committed byte boundary.
        """
        ledger = cls(jsonl_path=None)
        if not jsonl_path.exists():
            ledger._jsonl_path = jsonl_path
            return ledger

        raw_bytes = jsonl_path.read_bytes()
        raw_lines = raw_bytes.splitlines(keepends=True)
        pos = 0
        committed_end = 0
        pending_tx_id: str | None = None
        pending_tx_size: int = 0
        pending_tx: list[tuple[str, dict[str, Any]]] = []
        discarded_torn_records = 0

        for idx, raw_line in enumerate(raw_lines):
            is_last = idx == len(raw_lines) - 1
            line_len = len(raw_line)

            if not raw_line.strip():
                pos += line_len
                if not pending_tx and raw_line.endswith(b"\n"):
                    committed_end = pos
                continue

            if not raw_line.endswith(b"\n"):
                discarded_torn_records += len(pending_tx) + 1
                pending_tx.clear()
                pending_tx_id = None
                pending_tx_size = 0
                break

            try:
                record = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if is_last:
                    discarded_torn_records += len(pending_tx) + 1
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0
                    break
                raise ExecLabError(f"Corrupt non-tail JSONL line {idx + 1}") from exc

            if (
                not isinstance(record, dict)
                or "event_stream" not in record
                or "payload" not in record
                or not isinstance(record["event_stream"], str)
                or not isinstance(record["payload"], dict)
            ):
                if is_last:
                    discarded_torn_records += len(pending_tx) + 1
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0
                    break
                raise ExecLabError(f"Malformed non-tail JSONL record at line {idx + 1}")

            stream = record["event_stream"]
            payload = record["payload"]

            if "tx_id" in record:
                tx_id = record.get("tx_id")
                tx_index = record.get("tx_index")
                tx_size = record.get("tx_size")
                tx_commit = record.get("tx_commit")
                valid_tx_meta = (
                    isinstance(tx_id, str)
                    and bool(tx_id)
                    and type(tx_index) is int
                    and type(tx_size) is int
                    and tx_size >= 1
                    and 0 <= tx_index < tx_size
                    and isinstance(tx_commit, bool)
                )
                if not valid_tx_meta:
                    if is_last:
                        discarded_torn_records += len(pending_tx) + 1
                        pending_tx.clear()
                        pending_tx_id = None
                        pending_tx_size = 0
                        break
                    raise ExecLabError(f"Malformed transaction metadata at line {idx + 1}")

                if pending_tx and tx_id != pending_tx_id:
                    discarded_torn_records += len(pending_tx)
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0

                if not pending_tx:
                    if tx_index != 0:
                        discarded_torn_records += 1
                        pos += line_len
                        continue
                    pending_tx_id = tx_id
                    pending_tx_size = tx_size
                elif tx_size != pending_tx_size or tx_index != len(pending_tx):
                    discarded_torn_records += len(pending_tx) + 1
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0
                    if is_last:
                        break
                    pos += line_len
                    continue

                pending_tx.append((stream, payload))
                pos += line_len

                if tx_commit:
                    if len(pending_tx) != pending_tx_size:
                        discarded_torn_records += len(pending_tx)
                        pending_tx.clear()
                        pending_tx_id = None
                        pending_tx_size = 0
                        continue
                    expected_tx_id = sha256_canonical(
                        [{"event_stream": s, "payload": p} for s, p in pending_tx]
                    )[:24]
                    if expected_tx_id != pending_tx_id:
                        if is_last:
                            discarded_torn_records += len(pending_tx)
                            pending_tx.clear()
                            pending_tx_id = None
                            pending_tx_size = 0
                            break
                        raise ExecLabError(
                            f"Transaction digest mismatch for tx_id={pending_tx_id!r}"
                        )
                    constructed: list[tuple[str, Any]] = []
                    for s_name, p_dict in pending_tx:
                        ev_cls = _ALL_PERSISTED_EVENT_CLASSES.get(s_name)
                        if ev_cls is None:
                            raise ExecLabError(f"Unknown event_stream in JSONL: {s_name!r}")
                        constructed.append((s_name, ev_cls(**p_dict)))
                    for s_name, ev_obj in constructed:
                        ledger._append_parsed(s_name, ev_obj)
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0
                    committed_end = pos
            else:
                if pending_tx:
                    discarded_torn_records += len(pending_tx)
                    pending_tx.clear()
                    pending_tx_id = None
                    pending_tx_size = 0
                event_cls = _ALL_PERSISTED_EVENT_CLASSES.get(stream)
                if event_cls is None:
                    raise ExecLabError(f"Unknown event_stream in JSONL: {stream!r}")
                event = event_cls(**payload)
                ledger._append_parsed(stream, event)
                pos += line_len
                committed_end = pos

        if pending_tx:
            discarded_torn_records += len(pending_tx)
            pending_tx.clear()

        ledger._discarded_torn_records = discarded_torn_records
        if committed_end < len(raw_bytes):
            try:
                fh = jsonl_path.open("r+b")
            except PermissionError:
                fh = None
            if fh is not None:
                try:
                    with fh:
                        fh.truncate(committed_end)
                        ledger._fsync_fh(fh)
                except OSError as exc:
                    ledger._persistence_uncertain = True
                    ledger._persistence_error = f"from_jsonl truncate/fsync failed: {exc}"
                    raise
        ledger._jsonl_path = jsonl_path
        return ledger


# ---------------------------------------------------------------------------
# Spec 3.2 & 3.3 Machine-Readable Schema Exporter
# ---------------------------------------------------------------------------


def export_execution_event_schema() -> dict[str, Any]:
    """Export machine-readable Spec 3.2/3.3 schema contract for ``execution_event_schema.json``."""
    tables: dict[str, Any] = {}
    for stream_name, cls in _EVENT_CLASSES.items():
        tables[stream_name] = {
            "event_class": cls.__name__,
            "field_count": len(fields(cls)),
            "fields": [{"name": f.name, "type": str(f.type)} for f in fields(cls)],
        }
    return {
        "schema": "r22.v21.exec_lab.execution_event_schema.v1",
        "encoding": {
            "numeric_precision": "exact_decimal_string (40-digit Decimal context, ROUND_HALF_EVEN)",
            "timestamps": "int64 UTC epoch nanoseconds distinguishing exchange_event_ns, receive_ns, and monotonic processing_ns + UTC epoch milliseconds (origin_ms, feature_asof_ms)",
            "storage_format": "append_only_jsonl_or_in_memory",
        },
        "lineage_chain": [
            "signal_id",
            "pair_id",
            "intent_id",
            "client_order_id",
            "fill_id",
            "markout_events(fill_id, horizon_ms)",
        ],
        "markout_rules": {
            "horizons_ms": list(MARKOUT_HORIZONS_MS),
            "tick_quote_max_staleness_ms": MARKOUT_MAX_TICK_STALENESS_MS,
            "bar_5m_sub_bar_policy": "null_and_invalid_never_interpolate",
            "pnl_accounting_policy": "diagnostic_only_never_subtracted_second_time",
        },
        "execution_quality_formulas": {
            "realized_slippage_bps": "1e4 * d * (VWAP - P_0) / P_0 (+ = cost)",
            "maker_fill_rate": {
                "count_full_fill_rate": "count(full_maker_fills) / count(post_only_orders)",
                "qty_weighted_maker_fill_rate": "sum(Q_maker) / sum(Q_post_only)",
                "notional_weighted_maker_fill_rate": "sum(Q_maker * P_ref) / sum(Q_post_only * P_ref)",
                "reject_rate": "count(post_only_rejects) / count(post_only_orders)",
                "partial_fill_rate": "count(0 < Q_maker < Q_post_only) / count(post_only_orders)",
                "timeout_fallback_rate": "count(timeout_fallbacks) / count(post_only_orders)",
            },
            "adverse_selection_bps": "-1e4 * d * (Mid_{fill+h} - P_fill) / P_fill (diagnostic only)",
            "timeout_cost_bps": "1e4 * (sum(Q_fb * d * (P_fb - P_0)) + Fee_fb) / sum(Q_req * P_0)",
            "protective_gap_bps": "1e4 * d_exit * (P_actual - P_shadow) / P_shadow (+ = cost)",
            "execution_lift_usdt": "PnL_observed - PnL_shadow on identical pair_id (single-counted)",
        },
        "tables": tables,
        "auxiliary_durability_streams": {
            "risk_state_events": {
                "event_class": RiskStateEvent.__name__,
                "field_count": len(fields(RiskStateEvent)),
                "fields": [{"name": f.name, "type": str(f.type)} for f in fields(RiskStateEvent)],
            }
        },
    }
