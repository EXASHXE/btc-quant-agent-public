"""Offline execution sinks, synthetic fault matrix, dual-sink coordinator & DEV slice loader.

Strictly offline (``TRADE_MODE=DISABLED``):
  - Instantiates ONLY ``OFFLINE_REPLAY``, ``SYNTHETIC_LIVE``, and ``SHADOW_SIM``.
  - Refuses ``ExecutionSinkKind.LIVE`` fail-closed with ``ExecutionDisabledError``.
  - Zero credentials, zero Layer 2 reads, zero network calls, zero Sealed Holdout
    (``>= 2026-05-01T00:00:00Z``) access.
"""

from __future__ import annotations

import heapq
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .contracts import (
    BPS_SCALE,
    DEV_CUTOFF_MS,
    MARKOUT_HORIZONS_MS,
    NS_PER_MS,
    ONE,
    ZERO,
    AccountState,
    AdmissionStatus,
    DataDomain,
    ExecLabError,
    ExecutionDisabledError,
    ExecutionSink,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    LiveExecutionSinkContract,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    PairedIntentBundle,
    RejectCode,
    SignalIntent,
    SinkOrderRequest,
    StateMachineViolationError,
    TimeInForce,
    TradeMode,
    canonical_jsonable,
    emit_paired_intent_bundle,
    exact_decimal,
    make_client_order_id,
    parse_decimal,
    require_trade_mode_enabled,
    sha256_canonical,
    validate_data_domain,
    validate_utc_ns,
)
from .filters import (
    BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    PINNED_PROXY_TERMINAL_FILTERS,
    EffectiveFilterSpec,
    evaluate_order_sizing,
    resolve_effective_filter,
)
from .ledger import (
    ExecutionLiftResult,
    MakerOrderOutcome,
    PairedPnLDecomposition,
    TimeoutFallbackLeg,
    build_markout_event,
    compute_execution_lift,
    compute_maker_fill_metrics,
    compute_protective_gap_bps,
    compute_realized_slippage_bps,
    compute_timeout_cost_bps,
)
from .state_machine import (
    ExecutionSafetyEngine,
    RecoveryResult,
    SafetyEngineConfig,
)

DEFAULT_WAVE1_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE1-20261218")
DEMO_STRATEGY_HASH = "v21_sleeve_a_frozen_25e8a76"
DEMO_SIZING_HASH = "mod175_batch_v21_exec_lab"


# ---------------------------------------------------------------------------
# Strictly Offline Execution Sinks (Zero Network / Zero Exchange Code)
# ---------------------------------------------------------------------------


class SimulatedExchangeSink(ExecutionSink):
    """Deterministic offline simulated exchange sink with isolated account state."""

    def __init__(
        self,
        sink_kind: ExecutionSinkKind,
        *,
        initial_cash: Decimal,
        maker_fee_bps: Decimal = Decimal("2.0"),
        taker_fee_bps: Decimal = Decimal("5.0"),
    ) -> None:
        if sink_kind == ExecutionSinkKind.LIVE:
            require_trade_mode_enabled()
            raise ExecutionDisabledError("EXEC-10: LIVE sink cannot be instantiated offline")
        self.sink_kind = sink_kind
        self.cash: Decimal = parse_decimal(initial_cash, name="initial_cash")
        self.maker_fee_bps: Decimal = parse_decimal(maker_fee_bps, name="maker_fee_bps")
        self.taker_fee_bps: Decimal = parse_decimal(taker_fee_bps, name="taker_fee_bps")
        self.total_fees_usdt: Decimal = ZERO
        self.connection_epoch: int = 1
        self.positions: dict[str, Decimal] = {}
        self.open_orders: dict[str, ObservedOrderSnapshot] = {}
        self.terminal_orders: dict[str, ObservedOrderSnapshot] = {}
        self.fills: list[ObservedFillRecord] = []
        self.funding_settlements: list[ObservedFundingRecord] = []
        self._fill_seq: int = 0

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        reject_reason: str | None = None,
        ack_delay_ns: int = 5_000_000,
    ) -> dict[str, Any]:
        validate_utc_ns(request.submit_ns, name="submit_ns")
        ev_ns = request.submit_ns + ack_delay_ns
        if reject_reason is not None:
            snap = ObservedOrderSnapshot(
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                order_state=OrderState.REJECTED,
                original_qty=request.qty,
                cumulative_filled_qty=ZERO,
                remaining_qty=request.qty,
                order_px=request.price,
                reduce_only=request.reduce_only,
                intent_kind=request.intent_kind,
                exchange_event_ns=ev_ns,
                order_type=request.order_type,
                stop_px=request.stop_price,
            )
            self.terminal_orders[request.client_order_id] = snap
            return {
                "accepted": False,
                "status": OrderState.REJECTED.value,
                "reason": reject_reason,
                "exchange_event_ns": ev_ns,
            }

        snap = ObservedOrderSnapshot(
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            order_state=OrderState.ACKNOWLEDGED,
            original_qty=request.qty,
            cumulative_filled_qty=ZERO,
            remaining_qty=request.qty,
            order_px=request.price,
            reduce_only=request.reduce_only,
            intent_kind=request.intent_kind,
            exchange_event_ns=ev_ns,
            order_type=request.order_type,
            stop_px=request.stop_price,
        )
        self.open_orders[request.client_order_id] = snap
        return {
            "accepted": True,
            "status": OrderState.ACKNOWLEDGED.value,
            "exchange_event_ns": ev_ns,
        }

    def cancel_order(
        self,
        client_order_id: str,
        *,
        cancel_ns: int,
        expired: bool = False,
    ) -> dict[str, Any]:
        validate_utc_ns(cancel_ns, name="cancel_ns")
        snap = self.open_orders.pop(client_order_id, None)
        if snap is None:
            term = self.terminal_orders.get(client_order_id)
            return {
                "canceled": False,
                "status": term.order_state.value if term else "UNKNOWN",
                "exchange_event_ns": cancel_ns,
            }
        target_state = OrderState.EXPIRED if expired else OrderState.CANCELED
        updated = ObservedOrderSnapshot(
            client_order_id=snap.client_order_id,
            symbol=snap.symbol,
            side=snap.side,
            order_state=target_state,
            original_qty=snap.original_qty,
            cumulative_filled_qty=snap.cumulative_filled_qty,
            remaining_qty=snap.remaining_qty,
            order_px=snap.order_px,
            reduce_only=snap.reduce_only,
            intent_kind=snap.intent_kind,
            exchange_event_ns=cancel_ns,
            order_type=snap.order_type,
            stop_px=snap.stop_px,
        )
        self.terminal_orders[client_order_id] = updated
        return {
            "canceled": True,
            "status": target_state.value,
            "exchange_event_ns": cancel_ns,
        }

    @exact_decimal
    def execute_fill(
        self,
        *,
        client_order_id: str,
        fill_ns: int,
        fill_px: Decimal,
        fill_qty: Decimal,
        liquidity_role: LiquidityRole,
        arrival_mid: Decimal,
        reference_px: Decimal | None = None,
        shadow_fill_px: Decimal | None = None,
        pre_fill_mid: Decimal | None = None,
        bid_px: Decimal | None = None,
        ask_px: Decimal | None = None,
        bid_depth: Decimal | None = None,
        ask_depth: Decimal | None = None,
        fill_id: str | None = None,
    ) -> ObservedFillRecord:
        validate_utc_ns(fill_ns, name="fill_ns")
        snap = self.open_orders.get(client_order_id)
        if snap is None:
            raise ExecLabError(f"SimulatedExchangeSink: order {client_order_id!r} not open")
        px = parse_decimal(fill_px, name="fill_px")
        qty = parse_decimal(fill_qty, name="fill_qty")
        if qty <= ZERO or qty > snap.remaining_qty:
            raise ExecLabError(
                f"Invalid fill qty {qty} for order {client_order_id} (rem={snap.remaining_qty})"
            )

        # P0-02 / EXEC-06: Strict reduce-only clamping against live sink position at match time
        clamped = False
        exec_qty = qty
        if snap.reduce_only:
            cur_pos = self.positions.get(snap.symbol, ZERO)
            expected_side = (-1 if cur_pos > ZERO else 1) if cur_pos != ZERO else None
            if cur_pos == ZERO or snap.side != expected_side:
                expired_snap = ObservedOrderSnapshot(
                    client_order_id=snap.client_order_id,
                    symbol=snap.symbol,
                    side=snap.side,
                    order_state=OrderState.EXPIRED,
                    original_qty=snap.original_qty,
                    cumulative_filled_qty=snap.cumulative_filled_qty,
                    remaining_qty=snap.remaining_qty,
                    order_px=snap.order_px,
                    reduce_only=snap.reduce_only,
                    intent_kind=snap.intent_kind,
                    exchange_event_ns=fill_ns,
                    order_type=snap.order_type,
                    stop_px=snap.stop_px,
                )
                self.open_orders.pop(client_order_id, None)
                self.terminal_orders[client_order_id] = expired_snap
                raise StateMachineViolationError(
                    f"EXEC-06: SimulatedExchangeSink refused reduce-only fill on "
                    f"{client_order_id} (pos={cur_pos}, side={snap.side}); order expired"
                )
            max_reducible = abs(cur_pos)
            if qty > max_reducible:
                exec_qty = max_reducible
                clamped = True

        fee_bps = (
            self.maker_fee_bps if liquidity_role == LiquidityRole.MAKER else self.taker_fee_bps
        )
        fee_usdt = exec_qty * px * fee_bps / BPS_SCALE
        signed_qty = Decimal(snap.side) * exec_qty
        new_pos = self.positions.get(snap.symbol, ZERO) + signed_qty
        self.positions[snap.symbol] = new_pos
        self.cash -= signed_qty * px + fee_usdt
        self.total_fees_usdt += fee_usdt

        new_cum = snap.cumulative_filled_qty + exec_qty
        new_rem = snap.remaining_qty - exec_qty
        if new_rem == ZERO:
            new_state = OrderState.FILLED
        elif snap.reduce_only and (clamped or new_pos == ZERO):
            new_state = OrderState.EXPIRED
        else:
            new_state = OrderState.PARTIAL
        updated = ObservedOrderSnapshot(
            client_order_id=snap.client_order_id,
            symbol=snap.symbol,
            side=snap.side,
            order_state=new_state,
            original_qty=snap.original_qty,
            cumulative_filled_qty=new_cum,
            remaining_qty=new_rem,
            order_px=snap.order_px,
            reduce_only=snap.reduce_only,
            intent_kind=snap.intent_kind,
            exchange_event_ns=fill_ns,
            order_type=snap.order_type,
            stop_px=snap.stop_px,
        )
        if new_state in {OrderState.FILLED, OrderState.EXPIRED}:
            self.open_orders.pop(client_order_id)
            self.terminal_orders[client_order_id] = updated
        else:
            self.open_orders[client_order_id] = updated

        self._fill_seq += 1
        fid = fill_id or f"fill_{self.sink_kind.value.lower()}_{self._fill_seq:06d}"
        aggressor = snap.side if liquidity_role == LiquidityRole.TAKER else -snap.side
        rec = ObservedFillRecord(
            fill_id=fid,
            client_order_id=client_order_id,
            symbol=snap.symbol,
            side=snap.side,
            fill_ns=fill_ns,
            fill_px=px,
            fill_qty=exec_qty,
            aggressor_side=aggressor,
            liquidity_role=liquidity_role,
            fee_amount=fee_usdt,
            fee_asset="USDT",
            fee_usdt=fee_usdt,
            arrival_mid=parse_decimal(arrival_mid, name="arrival_mid"),
            pre_fill_mid=pre_fill_mid,
            bid_px=bid_px,
            ask_px=ask_px,
            bid_depth=bid_depth,
            ask_depth=ask_depth,
            reference_px=reference_px if reference_px is not None else arrival_mid,
            shadow_fill_px=shadow_fill_px,
            exchange_event_ns=fill_ns,
        )
        self.fills.append(rec)
        return rec

    @exact_decimal
    def settle_funding(
        self,
        *,
        settlement_id: str,
        symbol: str,
        settlement_ns: int,
        funding_rate: Decimal,
        mark_px: Decimal,
        mark_available_ns: int,
        funding_drift_usdt: Decimal = ZERO,
    ) -> ObservedFundingRecord:
        for existing in self.funding_settlements:
            if existing.settlement_id == settlement_id:
                return existing
        pos = self.positions.get(symbol, ZERO)
        rate = parse_decimal(funding_rate, name="funding_rate")
        mk = parse_decimal(mark_px, name="mark_px")
        expected = -pos * mk * rate
        observed = expected + parse_decimal(funding_drift_usdt, name="funding_drift_usdt")
        self.cash += observed
        rec = ObservedFundingRecord(
            settlement_id=settlement_id,
            symbol=symbol,
            settlement_ns=settlement_ns,
            signed_position_qty=pos,
            funding_rate=rate,
            mark_px=mk,
            mark_available_ns=mark_available_ns,
            observed_funding=observed,
        )
        self.funding_settlements.append(rec)
        return rec

    def query_account_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        validate_utc_ns(checkpoint_ns, name="checkpoint_ns")
        return ObservedAccountSnapshot(
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.connection_epoch,
            cash=self.cash,
            total_fees_usdt=self.total_fees_usdt,
            positions={s: q for s, q in self.positions.items() if q != ZERO},
            open_orders=tuple(self.open_orders.values()),
            fills=tuple(self.fills),
            funding_settlements=tuple(self.funding_settlements),
            terminal_orders=tuple(self.terminal_orders.values()),
        )


class OfflineReplaySink(SimulatedExchangeSink):
    """Offline replay sink (``OFFLINE_REPLAY``)."""

    def __init__(self, *, initial_cash: Decimal, **kwargs: Any) -> None:
        super().__init__(ExecutionSinkKind.OFFLINE_REPLAY, initial_cash=initial_cash, **kwargs)


class ShadowSimSink(SimulatedExchangeSink):
    """Isolated shadow simulation sink (``SHADOW_SIM``)."""

    def __init__(self, *, initial_cash: Decimal, **kwargs: Any) -> None:
        super().__init__(ExecutionSinkKind.SHADOW_SIM, initial_cash=initial_cash, **kwargs)


class SyntheticLiveSink(SimulatedExchangeSink):
    """Isolated synthetic live execution sink (``SYNTHETIC_LIVE``)."""

    def __init__(self, *, initial_cash: Decimal, **kwargs: Any) -> None:
        super().__init__(ExecutionSinkKind.SYNTHETIC_LIVE, initial_cash=initial_cash, **kwargs)


def create_execution_sink(
    sink_kind: ExecutionSinkKind | str,
    *,
    initial_cash: Decimal,
    trade_mode: TradeMode | str | None = None,
    maker_fee_bps: Decimal = Decimal("2.0"),
    taker_fee_bps: Decimal = Decimal("5.0"),
) -> ExecutionSink:
    """Instantiate ONLY offline sinks; fail closed with ``ExecutionDisabledError`` on ``LIVE``."""
    resolved = (
        sink_kind if isinstance(sink_kind, ExecutionSinkKind) else ExecutionSinkKind(sink_kind)
    )
    if resolved == ExecutionSinkKind.LIVE:
        require_trade_mode_enabled(trade_mode)
        raise ExecutionDisabledError(
            "EXEC-10: LIVE sink instantiation is strictly disabled in offline V21-EXEC-LAB"
        )
    if resolved == ExecutionSinkKind.OFFLINE_REPLAY:
        return OfflineReplaySink(
            initial_cash=initial_cash,
            maker_fee_bps=maker_fee_bps,
            taker_fee_bps=taker_fee_bps,
        )
    if resolved == ExecutionSinkKind.SHADOW_SIM:
        return ShadowSimSink(
            initial_cash=initial_cash,
            maker_fee_bps=maker_fee_bps,
            taker_fee_bps=taker_fee_bps,
        )
    if resolved == ExecutionSinkKind.SYNTHETIC_LIVE:
        return SyntheticLiveSink(
            initial_cash=initial_cash,
            maker_fee_bps=maker_fee_bps,
            taker_fee_bps=taker_fee_bps,
        )
    raise ExecLabError(f"Unsupported ExecutionSinkKind: {sink_kind!r}")


# ---------------------------------------------------------------------------
# Paired Execution Episode & Dual-Sink Coordinator (Spec 3.1, 3.2, 3.3, 3.6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PairedDemoEpisode:
    """Deterministic paired episode input derived from DEV Sleeve A origins (< 2026-05-01 UTC)."""

    signal: SignalIntent
    exit_reason: str
    resolution_ms: int
    shadow_entry_px: Decimal
    shadow_exit_px: Decimal
    live_entry_mode: str  # MAKER_FULL | MAKER_PARTIAL_FALLBACK | POST_ONLY_REJECT_FALLBACK
    live_maker_fraction: Decimal
    live_maker_price_improve_bps: Decimal
    live_fallback_slippage_bps: Decimal
    live_exit_mode: str  # MAKER_FULL | MAKER_PARTIAL_FALLBACK | PROTECTIVE_STOP
    live_exit_slippage_bps: Decimal
    protective_gap_bps: Decimal
    funding_rate: Decimal | None
    funding_settlement_ms: int | None
    markout_source: str  # TICK_QUOTE | BAR_5M
    markout_drifts_bps: Mapping[int, Decimal]  # horizon_ms -> signed move in direction of trade


@dataclass(frozen=True, slots=True)
class PairedEpisodeReport:
    """Per-pair execution report comparing SyntheticLive vs Shadow on identical ``pair_id``."""

    pair_id: str
    signal_id: str
    symbol: str
    side: int
    origin_ms: int
    exit_reason: str
    live_entry_mode: str
    live_exit_mode: str
    shadow_qty: Decimal
    live_qty: Decimal
    shadow_entry_vwap: Decimal
    live_entry_vwap: Decimal
    shadow_exit_vwap: Decimal
    live_exit_vwap: Decimal
    live_entry_slippage_bps: Decimal
    shadow_entry_slippage_bps: Decimal
    live_protective_gap_bps: Decimal | None
    execution_lift: ExecutionLiftResult
    markout_source: str

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


class DualSinkExecutionLab:
    """Atomic dual-sink coordinator enforcing EXEC-09 isolated SyntheticLive vs Shadow execution."""

    def __init__(
        self,
        *,
        run_id: str,
        initial_cash: Decimal = Decimal("10000"),
        strategy_hash: str = DEMO_STRATEGY_HASH,
        config_hash: str = "exec_lab_dual_sink_v1",
        risk_fraction: Decimal = Decimal("0.0175"),
    ) -> None:
        self.run_id = run_id
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")
        self.risk_fraction = parse_decimal(risk_fraction, name="risk_fraction")

        # Two completely independent sinks & safety engines (EXEC-09)
        self.live_sink = SyntheticLiveSink(
            initial_cash=self.initial_cash,
            maker_fee_bps=Decimal("2.0"),
            taker_fee_bps=Decimal("5.0"),
        )
        self.shadow_sink = ShadowSimSink(
            initial_cash=self.initial_cash,
            maker_fee_bps=Decimal("2.0"),
            taker_fee_bps=Decimal("5.0"),
        )
        self.live_engine = ExecutionSafetyEngine(
            SafetyEngineConfig(
                run_id=f"{run_id}_live",
                sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                initial_cash=self.initial_cash,
                strategy_hash=strategy_hash,
                config_hash=config_hash,
            )
        )
        self.shadow_engine = ExecutionSafetyEngine(
            SafetyEngineConfig(
                run_id=f"{run_id}_shadow",
                sink=ExecutionSinkKind.SHADOW_SIM,
                initial_cash=self.initial_cash,
                strategy_hash=strategy_hash,
                config_hash=config_hash,
            )
        )
        self.maker_outcomes: list[MakerOrderOutcome] = []
        self.timeout_fallback_legs: list[TimeoutFallbackLeg] = []
        self.total_post_only_requested_notional: Decimal = ZERO
        self.episode_reports: list[PairedEpisodeReport] = []
        self.reconciliation_checkpoints: list[dict[str, Any]] = []
        self.overlapping_episode_pairs_processed: int = 0
        self._active_prot_by_sink_sym: dict[tuple[str, str], str] = {}
        self._prot_seq_by_sink_sig: dict[tuple[str, str], int] = {}
        self.assert_state_isolation()

    def assert_state_isolation(self) -> bool:
        """Verify EXEC-09: Live and Shadow share zero mutable state objects."""
        checks = (
            self.live_engine is not self.shadow_engine,
            self.live_sink is not self.shadow_sink,
            self.live_engine.positions is not self.shadow_engine.positions,
            self.live_engine.orders is not self.shadow_engine.orders,
            self.live_engine.ledger is not self.shadow_engine.ledger,
            self.live_engine.active_protection_by_symbol
            is not self.shadow_engine.active_protection_by_symbol,
            self.live_sink.positions is not self.shadow_sink.positions,
            self.live_sink.open_orders is not self.shadow_sink.open_orders,
        )
        if not all(checks):
            raise StateMachineViolationError("EXEC-09 violated: shared mutable state detected")
        return True

    def bootstrap(self, *, checkpoint_ns: int) -> tuple[RecoveryResult, RecoveryResult]:
        r_live = self.live_engine.bootstrap_and_reconcile(
            checkpoint_ns=checkpoint_ns,
            observed_snapshot=self.live_sink.query_account_snapshot(checkpoint_ns=checkpoint_ns),
        )
        r_shd = self.shadow_engine.bootstrap_and_reconcile(
            checkpoint_ns=checkpoint_ns,
            observed_snapshot=self.shadow_sink.query_account_snapshot(checkpoint_ns=checkpoint_ns),
        )
        return r_live, r_shd

    def reconcile_both(self, *, checkpoint_ns: int, label: str) -> dict[str, Any]:
        r_live = self.live_engine.run_restart_recovery(
            self.live_sink.query_account_snapshot(checkpoint_ns=checkpoint_ns)
        )
        r_shd = self.shadow_engine.run_restart_recovery(
            self.shadow_sink.query_account_snapshot(checkpoint_ns=checkpoint_ns)
        )
        rec = {
            "label": label,
            "checkpoint_ns": checkpoint_ns,
            "live_zero_diff": r_live.zero_diff,
            "shadow_zero_diff": r_shd.zero_diff,
            "live_state": r_live.final_account_state.value,
            "shadow_state": r_shd.final_account_state.value,
            "live_reconciliation": canonical_jsonable(r_live.reconciliation_event),
            "shadow_reconciliation": canonical_jsonable(r_shd.reconciliation_event),
        }
        self.reconciliation_checkpoints.append(rec)
        return rec

    @exact_decimal
    def _place_and_ack_protection(
        self,
        *,
        engine: ExecutionSafetyEngine,
        sink: SimulatedExchangeSink,
        base_signal: SignalIntent,
        pair_id: str,
        parent_intent_id: str,
        flt: EffectiveFilterSpec,
        qty: Decimal,
        child_seq: int,
        now_ns: int,
        replaces_order_id: str | None = None,
    ) -> str:
        prot_sig = SignalIntent(
            strategy_hash=base_signal.strategy_hash,
            signal_id=base_signal.signal_id,
            symbol=base_signal.symbol,
            side=-base_signal.side,
            origin_ms=base_signal.origin_ms,
            feature_asof_ms=base_signal.feature_asof_ms,
            decision_ns=now_ns,
            decision_reference_px=base_signal.stop_px,
            decision_mark=base_signal.decision_mark or base_signal.decision_reference_px,
            requested_risk_usdt=ZERO,
            target_qty=qty,
            stop_px=base_signal.stop_px,
            exit_policy_id=base_signal.exit_policy_id,
            sizing_policy_hash=base_signal.sizing_policy_hash,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            data_domain=base_signal.data_domain,
            parent_intent_id=parent_intent_id,
        )
        adm = engine.admit_and_reserve_order(
            signal=prot_sig,
            filter_spec=flt,
            now_ns=now_ns,
            pair_id=pair_id,
            child_seq=child_seq,
            replaces_order_id=replaces_order_id,
        )
        if not adm.admitted or adm.order_request is None or adm.client_order_id is None:
            raise StateMachineViolationError(f"Failed to admit protective stop: {adm.detail}")
        engine.mark_submitted(adm.client_order_id, submit_ns=now_ns)
        ack = sink.submit_order(adm.order_request, ack_delay_ns=2_000_000)
        engine.on_order_ack(
            adm.client_order_id,
            ack_ns=ack["exchange_event_ns"] + 500_000,
            exchange_event_ns=ack["exchange_event_ns"],
        )
        return adm.client_order_id

    @exact_decimal
    def _record_markouts(
        self,
        *,
        engine: ExecutionSafetyEngine,
        fill: ObservedFillRecord,
        source: str,
        drifts_bps: Mapping[int, Decimal],
    ) -> Decimal | None:
        as_300s: Decimal | None = None
        for h_ms in MARKOUT_HORIZONS_MS:
            drift = drifts_bps.get(h_ms, ZERO)
            future_mid = fill.fill_px * (ONE + Decimal(fill.side) * drift / BPS_SCALE)
            if source == "BAR_5M" and h_ms < 300_000:
                mo = build_markout_event(
                    fill_id=fill.fill_id,
                    fill_ns=fill.fill_ns,
                    fill_px=fill.fill_px,
                    side=fill.side,
                    horizon_ms=h_ms,
                    source="BAR_5M",
                )
            else:
                # Tick quote arrives within 250ms staleness (<= 1s rule)
                obs_ns = (
                    fill.fill_ns
                    + h_ms * NS_PER_MS
                    + (250 * NS_PER_MS if source == "TICK_QUOTE" else 0)
                )
                mo = build_markout_event(
                    fill_id=fill.fill_id,
                    fill_ns=fill.fill_ns,
                    fill_px=fill.fill_px,
                    side=fill.side,
                    horizon_ms=h_ms,
                    source=source,
                    observation_ns=obs_ns,
                    mid_px=future_mid,
                    mark_px=future_mid,
                )
            engine.ledger.append_markout(mo)
            if h_ms == 300_000 and mo.valid:
                as_300s = mo.adverse_selection_bps
        return as_300s

    @exact_decimal
    def _sync_symbol_protection(
        self,
        *,
        sink_name: str,
        engine: ExecutionSafetyEngine,
        sink: SimulatedExchangeSink,
        base_signal: SignalIntent,
        pair_id: str,
        parent_intent_id: str,
        flt: EffectiveFilterSpec,
        now_ns: int,
    ) -> str | None:
        """Maintain EXEC-05 zero-naked-gap protective stop coverage for ``base_signal.symbol``."""
        sym = base_signal.symbol
        key = (sink_name, sym)
        pos = engine.positions.get(sym, ZERO)
        target_cov = abs(pos)
        old_prot_id = self._active_prot_by_sink_sym.get(key)
        old_ord = engine.orders.get(old_prot_id) if old_prot_id is not None else None
        old_active = (
            old_prot_id
            if (
                old_ord is not None
                and old_ord.state in {OrderState.ACKNOWLEDGED, OrderState.PARTIAL}
                and old_ord.remaining_qty > ZERO
            )
            else None
        )

        if target_cov == ZERO:
            if old_active is not None:
                engine.request_cancel(old_active, cancel_request_ns=now_ns + 1_000_000)
                c_ack = sink.cancel_order(old_active, cancel_ns=now_ns + 2_000_000)
                engine.on_cancel_ack(
                    old_active,
                    cancel_ack_ns=now_ns + 3_000_000,
                    exchange_event_ns=c_ack["exchange_event_ns"],
                )
            self._active_prot_by_sink_sym.pop(key, None)
            return None

        expected_side = -1 if pos > ZERO else 1
        expected_stop = engine.position_stop_px.get(sym, base_signal.stop_px)
        if (
            old_active is not None
            and old_ord is not None
            and old_ord.remaining_qty == target_cov
            and old_ord.side == expected_side
            and old_ord.stop_px == expected_stop
        ):
            return old_active

        # Place & ACK replacement stop covering full open position BEFORE canceling old stop!
        sig_key = (sink_name, base_signal.signal_id)
        next_seq = self._prot_seq_by_sink_sig.get(sig_key, -1) + 1
        if old_active is not None and old_ord is not None:
            next_seq = max(next_seq, old_ord.child_seq + 1)
        self._prot_seq_by_sink_sig[sig_key] = next_seq

        stop_px = engine.position_stop_px.get(sym, base_signal.stop_px)
        prot_base = SignalIntent(
            strategy_hash=base_signal.strategy_hash,
            signal_id=base_signal.signal_id,
            symbol=sym,
            side=-expected_side,
            origin_ms=base_signal.origin_ms,
            feature_asof_ms=base_signal.feature_asof_ms,
            decision_ns=now_ns,
            decision_reference_px=base_signal.decision_reference_px,
            decision_mark=base_signal.decision_mark or base_signal.decision_reference_px,
            requested_risk_usdt=ZERO,
            target_qty=target_cov,
            stop_px=stop_px,
            exit_policy_id=base_signal.exit_policy_id,
            sizing_policy_hash=base_signal.sizing_policy_hash,
            intent_kind=base_signal.intent_kind,
            order_type=base_signal.order_type,
            tif=base_signal.tif,
            reduce_only=False,
            data_domain=base_signal.data_domain,
            parent_intent_id=parent_intent_id,
        )
        new_prot_id = self._place_and_ack_protection(
            engine=engine,
            sink=sink,
            base_signal=prot_base,
            pair_id=pair_id,
            parent_intent_id=parent_intent_id,
            flt=flt,
            qty=target_cov,
            child_seq=next_seq,
            now_ns=now_ns,
            replaces_order_id=old_active,
        )
        self._active_prot_by_sink_sym[key] = new_prot_id

        if old_active is not None:
            engine.request_cancel(old_active, cancel_request_ns=now_ns + 4_000_000)
            oc_ack = sink.cancel_order(old_active, cancel_ns=now_ns + 5_000_000)
            engine.on_cancel_ack(
                old_active,
                cancel_ack_ns=now_ns + 6_000_000,
                exchange_event_ns=oc_ack["exchange_event_ns"],
            )
        return new_prot_id

    @exact_decimal
    def execute_paired_episodes(
        self,
        episodes: Sequence[PairedDemoEpisode],
        *,
        checkpoints: Sequence[tuple[int, str]] = (),
    ) -> list[PairedEpisodeReport]:
        """P1-02: Execute paired episodes & checkpoints on a unified chronological event stream.

        Interleaves entries, fills, TTL fallbacks, funding settlements, exits, and reconciliation
        checkpoints strictly in chronological order so overlapping trades share real-time portfolio
        risk/margin/NAV state and local processing timestamps stay strictly monotonic.
        """
        if not episodes:
            for cp_ns, cp_label in sorted(checkpoints, key=lambda x: x[0]):
                self.reconcile_both(checkpoint_ns=cp_ns, label=cp_label)
            return []

        ordered_eps = list(episodes)
        # Count chronological overlaps across input episodes
        for i in range(len(ordered_eps)):
            for j in range(i + 1, len(ordered_eps)):
                a, b = ordered_eps[i], ordered_eps[j]
                if a.signal.origin_ms < b.resolution_ms and b.signal.origin_ms < a.resolution_ms:
                    self.overlapping_episode_pairs_processed += 1

        @dataclass
        class _EpisodeState:
            idx: int
            ep: PairedDemoEpisode
            bundle: PairedIntentBundle
            flt: EffectiveFilterSpec
            ref_px: Decimal
            t_dec_ns: int
            t_fill_ns: int
            t_exit_ns: int
            admitted: bool = False
            shd_entry_coid: str | None = None
            shd_qty: Decimal = ZERO
            shd_entry_fills: list[ObservedFillRecord] = None  # type: ignore[assignment]
            shd_exit_fills: list[ObservedFillRecord] = None  # type: ignore[assignment]
            shd_funding: Decimal = ZERO
            shd_open_qty: Decimal = ZERO
            live_entry_coid: str | None = None
            live_req_qty: Decimal = ZERO
            live_budget: Decimal = ZERO
            effective_entry_mode: str = "MAKER_FULL"
            live_maker_qty: Decimal = ZERO
            live_rem_qty: Decimal = ZERO
            live_q_stop: Decimal = ZERO
            live_q_unit: Decimal = ZERO
            live_entry_fills: list[ObservedFillRecord] = None  # type: ignore[assignment]
            live_exit_fills: list[ObservedFillRecord] = None  # type: ignore[assignment]
            live_funding: Decimal = ZERO
            live_open_qty: Decimal = ZERO
            live_prot_gap_bps: Decimal | None = None
            as_diag_bps: Decimal | None = None

            def __post_init__(self) -> None:
                self.shd_entry_fills = []
                self.shd_exit_fills = []
                self.live_entry_fills = []
                self.live_exit_fills = []

        states: dict[int, _EpisodeState] = {}
        active_by_sym: dict[str, list[_EpisodeState]] = defaultdict(list)
        # Heap items: (scheduled_ns, priority, ep_idx, tie_seq, event_kind, payload)
        heap: list[tuple[int, int, int, int, str, Any]] = []
        tie_seq = 0

        def _push(ts_ns: int, priority: int, ep_idx: int, kind: str, payload: Any = None) -> None:
            nonlocal tie_seq
            tie_seq += 1
            heapq.heappush(heap, (ts_ns, priority, ep_idx, tie_seq, kind, payload))

        for idx, ep in enumerate(ordered_eps):
            t_dec_ns = ep.signal.origin_ms * NS_PER_MS
            t_exit_ns = ep.resolution_ms * NS_PER_MS
            t_fill_ns = min(
                t_dec_ns + 5_000_000_000, max(t_dec_ns + 20_000_000, t_exit_ns - 60_000_000)
            )
            flt = resolve_effective_filter(ep.signal.symbol, ep.signal.origin_ms)
            if flt is None:
                flt = PINNED_PROXY_TERMINAL_FILTERS[ep.signal.symbol]
            bundle = emit_paired_intent_bundle(ep.signal, child_seq=0)
            states[idx] = _EpisodeState(
                idx=idx,
                ep=ep,
                bundle=bundle,
                flt=flt,
                ref_px=ep.signal.decision_reference_px,
                t_dec_ns=t_dec_ns,
                t_fill_ns=t_fill_ns,
                t_exit_ns=t_exit_ns,
            )
            _push(t_dec_ns, 10, idx, "ENTRY_START")

        for cp_ns, cp_label in checkpoints:
            _push(cp_ns, 50, -1, "CHECKPOINT", cp_label)

        batch_reports: list[PairedEpisodeReport] = []

        while heap:
            ev_ns, _prio, ep_idx, _seq, kind, payload = heapq.heappop(heap)

            if kind == "CHECKPOINT":
                self.reconcile_both(checkpoint_ns=ev_ns, label=str(payload))
                continue

            st = states[ep_idx]
            ep = st.ep
            sym = ep.signal.symbol
            ref_px = st.ref_px
            flt = st.flt
            bundle = st.bundle

            if kind == "ENTRY_START":
                # Independent NAV-based risk budgets on each isolated engine (EXEC-09)
                shd_nav = self.shadow_engine.marked_nav({sym: ref_px})
                live_nav = self.live_engine.marked_nav({sym: ref_px})
                shd_budget = min(ep.signal.requested_risk_usdt, shd_nav * self.risk_fraction)
                live_budget = min(ep.signal.requested_risk_usdt, live_nav * self.risk_fraction)
                st.live_budget = live_budget

                shd_adm = self.shadow_engine.admit_and_reserve_order(
                    signal=ep.signal,
                    filter_spec=flt,
                    now_ns=ev_ns,
                    pair_id=bundle.pair_id,
                    intent_id=bundle.shadow_plan.intent_id,
                    child_seq=0,
                    granted_risk_usdt=shd_budget,
                )
                if (
                    not shd_adm.admitted
                    or shd_adm.order_request is None
                    or shd_adm.client_order_id is None
                ):
                    continue

                live_adm = self.live_engine.admit_and_reserve_order(
                    signal=ep.signal,
                    filter_spec=flt,
                    now_ns=ev_ns,
                    pair_id=bundle.pair_id,
                    intent_id=bundle.synthetic_live_plan.intent_id,
                    child_seq=0,
                    granted_risk_usdt=live_budget,
                )
                if (
                    not live_adm.admitted
                    or live_adm.order_request is None
                    or live_adm.client_order_id is None
                ):
                    # Cancel/reject unused shadow reservation cleanly so sinks stay paired
                    self.shadow_engine.on_order_reject(
                        shd_adm.client_order_id,
                        event_ns=ev_ns + 500_000,
                        reason="PAIRED_LIVE_REJECTED",
                    )
                    continue

                st.admitted = True
                st.shd_entry_coid = shd_adm.client_order_id
                st.shd_qty = shd_adm.order_request.qty
                st.live_entry_coid = live_adm.client_order_id
                st.live_req_qty = live_adm.order_request.qty
                st.live_q_stop = (
                    live_adm.sizing.stop_px
                    if live_adm.sizing and live_adm.sizing.stop_px
                    else ep.signal.stop_px
                )
                st.live_q_unit = (
                    live_adm.sizing.unit_risk if live_adm.sizing else abs(ref_px - st.live_q_stop)
                )
                self.total_post_only_requested_notional += st.live_req_qty * ref_px

                # Submit & ACK Shadow entry
                self.shadow_engine.mark_submitted(
                    shd_adm.client_order_id, submit_ns=ev_ns + 1_000_000
                )
                shd_ack = self.shadow_sink.submit_order(shd_adm.order_request)
                self.shadow_engine.on_order_ack(
                    shd_adm.client_order_id,
                    ack_ns=shd_ack["exchange_event_ns"] + 1_000_000,
                    exchange_event_ns=shd_ack["exchange_event_ns"],
                )

                # Determine Live entry mode and submit post-only order
                if ep.live_entry_mode == "MAKER_PARTIAL_FALLBACK":
                    raw_part = st.live_req_qty * ep.live_maker_fraction
                    cand_maker = (raw_part // flt.lot_step) * flt.lot_step
                    cand_rem = st.live_req_qty - cand_maker
                    can_split = (
                        cand_maker >= flt.min_qty
                        and cand_rem >= flt.min_qty
                        and cand_rem * ref_px >= flt.min_notional
                    )
                    if can_split:
                        st.effective_entry_mode = "MAKER_PARTIAL_FALLBACK"
                        st.live_maker_qty = cand_maker
                        st.live_rem_qty = cand_rem
                    else:
                        st.effective_entry_mode = "MAKER_FULL"
                else:
                    st.effective_entry_mode = ep.live_entry_mode

                self.live_engine.mark_submitted(
                    live_adm.client_order_id, submit_ns=ev_ns + 1_000_000
                )
                if st.effective_entry_mode == "POST_ONLY_REJECT_FALLBACK":
                    rej = self.live_sink.submit_order(
                        live_adm.order_request, reject_reason="GTX_POST_ONLY_WOULD_CROSS"
                    )
                    self.live_engine.on_order_reject(
                        live_adm.client_order_id,
                        event_ns=rej["exchange_event_ns"] + 500_000,
                        reason="GTX_POST_ONLY_WOULD_CROSS",
                        exchange_event_ns=rej["exchange_event_ns"],
                    )
                else:
                    ack = self.live_sink.submit_order(live_adm.order_request)
                    self.live_engine.on_order_ack(
                        live_adm.client_order_id,
                        ack_ns=ack["exchange_event_ns"] + 1_000_000,
                        exchange_event_ns=ack["exchange_event_ns"],
                    )

                _push(st.t_fill_ns, 20, ep_idx, "ENTRY_FILL")
                continue

            if kind == "ENTRY_FILL":
                assert st.shd_entry_coid is not None and st.live_entry_coid is not None
                maker_px = ref_px * (
                    ONE - Decimal(ep.signal.side) * ep.live_maker_price_improve_bps / BPS_SCALE
                )
                fallback_px = ref_px * (
                    ONE + Decimal(ep.signal.side) * ep.live_fallback_slippage_bps / BPS_SCALE
                )

                # Shadow entry fill + EXEC-05 protection
                shd_entry_fill = self.shadow_sink.execute_fill(
                    client_order_id=st.shd_entry_coid,
                    fill_ns=ev_ns,
                    fill_px=ep.shadow_entry_px,
                    fill_qty=st.shd_qty,
                    liquidity_role=LiquidityRole.TAKER,
                    arrival_mid=ref_px,
                    reference_px=ref_px,
                    shadow_fill_px=ep.shadow_entry_px,
                )
                self.shadow_engine.on_fill(shd_entry_fill, receive_ns=ev_ns)
                st.shd_entry_fills.append(shd_entry_fill)
                st.shd_open_qty += shd_entry_fill.fill_qty
                self._sync_symbol_protection(
                    sink_name="shadow",
                    engine=self.shadow_engine,
                    sink=self.shadow_sink,
                    base_signal=ep.signal,
                    pair_id=bundle.pair_id,
                    parent_intent_id=bundle.shadow_plan.intent_id,
                    flt=flt,
                    now_ns=ev_ns + 1_000_000,
                )

                # Live entry fill + EXEC-05 protection
                if st.effective_entry_mode == "MAKER_FULL":
                    f_maker = self.live_sink.execute_fill(
                        client_order_id=st.live_entry_coid,
                        fill_ns=ev_ns,
                        fill_px=maker_px,
                        fill_qty=st.live_req_qty,
                        liquidity_role=LiquidityRole.MAKER,
                        arrival_mid=ref_px,
                        reference_px=ref_px,
                        shadow_fill_px=ep.shadow_entry_px,
                    )
                    self.live_engine.on_fill(f_maker, receive_ns=ev_ns)
                    st.live_entry_fills.append(f_maker)
                    st.live_open_qty += f_maker.fill_qty
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )
                    val = self._record_markouts(
                        engine=self.live_engine,
                        fill=f_maker,
                        source=ep.markout_source,
                        drifts_bps=ep.markout_drifts_bps,
                    )
                    if val is not None:
                        st.as_diag_bps = val
                    self.maker_outcomes.append(
                        MakerOrderOutcome(
                            requested_qty=st.live_req_qty,
                            maker_filled_qty=st.live_req_qty,
                            reference_px=ref_px,
                        )
                    )
                elif st.effective_entry_mode == "MAKER_PARTIAL_FALLBACK":
                    f_part = self.live_sink.execute_fill(
                        client_order_id=st.live_entry_coid,
                        fill_ns=ev_ns,
                        fill_px=maker_px,
                        fill_qty=st.live_maker_qty,
                        liquidity_role=LiquidityRole.MAKER,
                        arrival_mid=ref_px,
                        reference_px=ref_px,
                        shadow_fill_px=ep.shadow_entry_px,
                    )
                    self.live_engine.on_fill(f_part, receive_ns=ev_ns)
                    st.live_entry_fills.append(f_part)
                    st.live_open_qty += f_part.fill_qty
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )
                    val = self._record_markouts(
                        engine=self.live_engine,
                        fill=f_part,
                        source=ep.markout_source,
                        drifts_bps=ep.markout_drifts_bps,
                    )
                    if val is not None:
                        st.as_diag_bps = val
                    t_ttl_ns = min(ev_ns + 30_000_000_000, st.t_exit_ns - 30_000_000)
                    _push(t_ttl_ns, 25, ep_idx, "TTL_FALLBACK")
                else:
                    # POST_ONLY_REJECT_FALLBACK
                    fb_sig = SignalIntent(
                        strategy_hash=ep.signal.strategy_hash,
                        signal_id=ep.signal.signal_id,
                        symbol=sym,
                        side=ep.signal.side,
                        origin_ms=ep.signal.origin_ms,
                        feature_asof_ms=ep.signal.feature_asof_ms,
                        decision_ns=ev_ns - 2_000_000,
                        decision_reference_px=ref_px,
                        decision_mark=ref_px,
                        requested_risk_usdt=st.live_budget,
                        target_qty=st.live_req_qty,
                        stop_px=ep.signal.stop_px,
                        exit_policy_id=ep.signal.exit_policy_id,
                        sizing_policy_hash=ep.signal.sizing_policy_hash,
                        intent_kind=IntentKind.ENTRY,
                        order_type=OrderType.MARKET,
                        tif=TimeInForce.IOC,
                        reduce_only=False,
                        data_domain=ep.signal.data_domain,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                    )
                    fb_adm = self.live_engine.admit_and_reserve_order(
                        signal=fb_sig,
                        filter_spec=flt,
                        now_ns=ev_ns - 2_000_000,
                        pair_id=bundle.pair_id,
                        child_seq=1,
                        granted_risk_usdt=st.live_budget,
                        replaces_order_id=st.live_entry_coid,
                        fallback_reason="POST_ONLY_REJECT_FALLBACK",
                    )
                    assert fb_adm.admitted and fb_adm.order_request and fb_adm.client_order_id
                    self.live_engine.mark_submitted(
                        fb_adm.client_order_id, submit_ns=ev_ns - 1_000_000
                    )
                    fb_ack = self.live_sink.submit_order(fb_adm.order_request)
                    self.live_engine.on_order_ack(
                        fb_adm.client_order_id,
                        ack_ns=fb_ack["exchange_event_ns"] + 500_000,
                        exchange_event_ns=fb_ack["exchange_event_ns"],
                    )
                    f_fb = self.live_sink.execute_fill(
                        client_order_id=fb_adm.client_order_id,
                        fill_ns=ev_ns,
                        fill_px=fallback_px,
                        fill_qty=fb_adm.order_request.qty,
                        liquidity_role=LiquidityRole.TAKER,
                        arrival_mid=ref_px,
                        reference_px=ref_px,
                        shadow_fill_px=ep.shadow_entry_px,
                    )
                    self.live_engine.on_fill(f_fb, receive_ns=ev_ns)
                    st.live_entry_fills.append(f_fb)
                    st.live_open_qty += f_fb.fill_qty
                    self.timeout_fallback_legs.append(
                        TimeoutFallbackLeg(
                            qty_fb=f_fb.fill_qty,
                            side=ep.signal.side,
                            fill_px_fb=f_fb.fill_px,
                            reference_px_0=ref_px,
                            fee_fb_usdt=f_fb.fee_usdt,
                        )
                    )
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )
                    val = self._record_markouts(
                        engine=self.live_engine,
                        fill=f_fb,
                        source=ep.markout_source,
                        drifts_bps=ep.markout_drifts_bps,
                    )
                    if val is not None:
                        st.as_diag_bps = val
                    self.maker_outcomes.append(
                        MakerOrderOutcome(
                            requested_qty=st.live_req_qty,
                            maker_filled_qty=ZERO,
                            reference_px=ref_px,
                            rejected_post_only=True,
                            timed_out_to_fallback=True,
                        )
                    )

                active_by_sym[sym].append(st)
                if ep.funding_rate is not None and ep.funding_settlement_ms is not None:
                    f_ns = ep.funding_settlement_ms * NS_PER_MS
                    if ev_ns < f_ns < st.t_exit_ns:
                        _push(f_ns, 30, ep_idx, "FUNDING")
                _push(st.t_exit_ns, 40, ep_idx, "EXIT")
                continue

            if kind == "TTL_FALLBACK":
                assert st.live_entry_coid is not None
                fallback_px = ref_px * (
                    ONE + Decimal(ep.signal.side) * ep.live_fallback_slippage_bps / BPS_SCALE
                )
                self.live_engine.request_cancel(st.live_entry_coid, cancel_request_ns=ev_ns)
                c_ack = self.live_sink.cancel_order(st.live_entry_coid, cancel_ns=ev_ns + 1_000_000)
                self.live_engine.on_cancel_ack(
                    st.live_entry_coid,
                    cancel_ack_ns=ev_ns + 2_000_000,
                    exchange_event_ns=c_ack["exchange_event_ns"],
                )
                fb_sig = SignalIntent(
                    strategy_hash=ep.signal.strategy_hash,
                    signal_id=ep.signal.signal_id,
                    symbol=sym,
                    side=ep.signal.side,
                    origin_ms=ep.signal.origin_ms,
                    feature_asof_ms=ep.signal.feature_asof_ms,
                    decision_ns=ev_ns + 3_000_000,
                    decision_reference_px=ref_px,
                    decision_mark=ref_px,
                    requested_risk_usdt=st.live_rem_qty * st.live_q_unit,
                    target_qty=st.live_rem_qty,
                    stop_px=st.live_q_stop,
                    exit_policy_id=ep.signal.exit_policy_id,
                    sizing_policy_hash=ep.signal.sizing_policy_hash,
                    intent_kind=IntentKind.ENTRY,
                    order_type=OrderType.MARKET,
                    tif=TimeInForce.IOC,
                    reduce_only=False,
                    data_domain=ep.signal.data_domain,
                    parent_intent_id=bundle.synthetic_live_plan.intent_id,
                )
                fb_adm = self.live_engine.admit_and_reserve_order(
                    signal=fb_sig,
                    filter_spec=flt,
                    now_ns=ev_ns + 3_000_000,
                    pair_id=bundle.pair_id,
                    child_seq=1,
                    replaces_order_id=st.live_entry_coid,
                    fallback_reason="TTL_TIMEOUT_TAKER_FALLBACK",
                )
                if fb_adm.admitted and fb_adm.order_request and fb_adm.client_order_id:
                    self.live_engine.mark_submitted(
                        fb_adm.client_order_id, submit_ns=ev_ns + 4_000_000
                    )
                    fb_ack = self.live_sink.submit_order(fb_adm.order_request)
                    self.live_engine.on_order_ack(
                        fb_adm.client_order_id,
                        ack_ns=fb_ack["exchange_event_ns"] + 500_000,
                        exchange_event_ns=fb_ack["exchange_event_ns"],
                    )
                    f_fb = self.live_sink.execute_fill(
                        client_order_id=fb_adm.client_order_id,
                        fill_ns=ev_ns + 10_000_000,
                        fill_px=fallback_px,
                        fill_qty=fb_adm.order_request.qty,
                        liquidity_role=LiquidityRole.TAKER,
                        arrival_mid=ref_px,
                        reference_px=ref_px,
                        shadow_fill_px=ep.shadow_entry_px,
                    )
                    self.live_engine.on_fill(f_fb, receive_ns=ev_ns + 10_000_000)
                    st.live_entry_fills.append(f_fb)
                    st.live_open_qty += f_fb.fill_qty
                    self.timeout_fallback_legs.append(
                        TimeoutFallbackLeg(
                            qty_fb=f_fb.fill_qty,
                            side=ep.signal.side,
                            fill_px_fb=f_fb.fill_px,
                            reference_px_0=ref_px,
                            fee_fb_usdt=f_fb.fee_usdt,
                        )
                    )
                    val = self._record_markouts(
                        engine=self.live_engine,
                        fill=f_fb,
                        source=ep.markout_source,
                        drifts_bps=ep.markout_drifts_bps,
                    )
                    if val is not None:
                        st.as_diag_bps = val
                    # EXEC-05: Confirm replacement full-qty protective stop BEFORE canceling old stop
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 11_000_000,
                    )
                self.maker_outcomes.append(
                    MakerOrderOutcome(
                        requested_qty=st.live_req_qty,
                        maker_filled_qty=st.live_maker_qty,
                        reference_px=ref_px,
                        timed_out_to_fallback=True,
                    )
                )
                continue

            if kind == "FUNDING":
                assert ep.funding_rate is not None
                open_list = [x for x in active_by_sym.get(sym, []) if x.shd_open_qty > ZERO]
                if not open_list:
                    continue
                # Deduplicate funding at same (symbol, settlement_ns) across simultaneous same-symbol episodes
                shd_sid = f"fun_shd_{sym}_{ev_ns}"
                live_sid = f"fun_live_{sym}_{ev_ns}"
                shd_fun = self.shadow_sink.settle_funding(
                    settlement_id=shd_sid,
                    symbol=sym,
                    settlement_ns=ev_ns,
                    funding_rate=ep.funding_rate,
                    mark_px=ep.shadow_entry_px,
                    mark_available_ns=ev_ns - 1_000_000,
                )
                if self.shadow_engine.on_funding_settlement(shd_fun):
                    tot_shd_signed = sum(
                        (Decimal(x.ep.signal.side) * x.shd_open_qty for x in open_list), ZERO
                    )
                    if len(open_list) == 1 or tot_shd_signed == ZERO:
                        st.shd_funding += shd_fun.observed_funding
                    else:
                        allocated = ZERO
                        for idx_o, o_st in enumerate(open_list):
                            if idx_o == len(open_list) - 1:
                                share = shd_fun.observed_funding - allocated
                            else:
                                share = (
                                    shd_fun.observed_funding
                                    * (Decimal(o_st.ep.signal.side) * o_st.shd_open_qty)
                                    / tot_shd_signed
                                )
                                allocated += share
                            o_st.shd_funding += share

                live_fun = self.live_sink.settle_funding(
                    settlement_id=live_sid,
                    symbol=sym,
                    settlement_ns=ev_ns,
                    funding_rate=ep.funding_rate,
                    mark_px=ep.shadow_entry_px,
                    mark_available_ns=ev_ns - 1_000_000,
                )
                if self.live_engine.on_funding_settlement(live_fun):
                    tot_live_signed = sum(
                        (Decimal(x.ep.signal.side) * x.live_open_qty for x in open_list), ZERO
                    )
                    if len(open_list) == 1 or tot_live_signed == ZERO:
                        st.live_funding += live_fun.observed_funding
                    else:
                        allocated = ZERO
                        for idx_o, o_st in enumerate(open_list):
                            if idx_o == len(open_list) - 1:
                                share = live_fun.observed_funding - allocated
                            else:
                                share = (
                                    live_fun.observed_funding
                                    * (Decimal(o_st.ep.signal.side) * o_st.live_open_qty)
                                    / tot_live_signed
                                )
                                allocated += share
                            o_st.live_funding += share
                continue

            if kind == "EXIT":
                exit_side = -ep.signal.side
                # --- Shadow Exit ---
                shd_prot_id = self._active_prot_by_sink_sym.get(("shadow", sym))
                if ep.exit_reason == "PROTECTIVE" and shd_prot_id is not None:
                    shd_exit_fill = self.shadow_sink.execute_fill(
                        client_order_id=shd_prot_id,
                        fill_ns=ev_ns,
                        fill_px=ep.shadow_exit_px,
                        fill_qty=st.shd_open_qty,
                        liquidity_role=LiquidityRole.TAKER,
                        arrival_mid=ep.shadow_exit_px,
                        reference_px=ep.shadow_exit_px,
                        shadow_fill_px=ep.shadow_exit_px,
                    )
                    self.shadow_engine.on_fill(
                        shd_exit_fill, protective_gap_bps=ZERO, receive_ns=ev_ns
                    )
                    st.shd_exit_fills.append(shd_exit_fill)
                    st.shd_open_qty = ZERO
                    self._sync_symbol_protection(
                        sink_name="shadow",
                        engine=self.shadow_engine,
                        sink=self.shadow_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.shadow_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )
                else:
                    shd_exit_sig = SignalIntent(
                        strategy_hash=ep.signal.strategy_hash,
                        signal_id=ep.signal.signal_id,
                        symbol=sym,
                        side=exit_side,
                        origin_ms=ep.signal.origin_ms,
                        feature_asof_ms=ep.signal.feature_asof_ms,
                        decision_ns=ev_ns - 5_000_000,
                        decision_reference_px=ep.shadow_exit_px,
                        decision_mark=ep.shadow_exit_px,
                        requested_risk_usdt=ZERO,
                        target_qty=st.shd_open_qty,
                        stop_px=ZERO,
                        exit_policy_id=ep.signal.exit_policy_id,
                        sizing_policy_hash=ep.signal.sizing_policy_hash,
                        intent_kind=IntentKind.EXIT,
                        order_type=OrderType.MARKET,
                        tif=TimeInForce.IOC,
                        reduce_only=True,
                        data_domain=ep.signal.data_domain,
                        parent_intent_id=bundle.shadow_plan.intent_id,
                    )
                    shd_ex_adm = self.shadow_engine.admit_and_reserve_order(
                        signal=shd_exit_sig,
                        filter_spec=flt,
                        now_ns=ev_ns - 5_000_000,
                        pair_id=bundle.pair_id,
                        child_seq=0,
                    )
                    assert (
                        shd_ex_adm.admitted
                        and shd_ex_adm.order_request
                        and shd_ex_adm.client_order_id
                    )
                    self.shadow_engine.mark_submitted(
                        shd_ex_adm.client_order_id, submit_ns=ev_ns - 4_000_000
                    )
                    ex_ack = self.shadow_sink.submit_order(shd_ex_adm.order_request)
                    self.shadow_engine.on_order_ack(
                        shd_ex_adm.client_order_id,
                        ack_ns=ex_ack["exchange_event_ns"] + 500_000,
                        exchange_event_ns=ex_ack["exchange_event_ns"],
                    )
                    shd_exit_fill = self.shadow_sink.execute_fill(
                        client_order_id=shd_ex_adm.client_order_id,
                        fill_ns=ev_ns,
                        fill_px=ep.shadow_exit_px,
                        fill_qty=st.shd_open_qty,
                        liquidity_role=LiquidityRole.TAKER,
                        arrival_mid=ep.shadow_exit_px,
                        reference_px=ep.shadow_exit_px,
                        shadow_fill_px=ep.shadow_exit_px,
                    )
                    self.shadow_engine.on_fill(shd_exit_fill, receive_ns=ev_ns)
                    st.shd_exit_fills.append(shd_exit_fill)
                    st.shd_open_qty = ZERO
                    self._sync_symbol_protection(
                        sink_name="shadow",
                        engine=self.shadow_engine,
                        sink=self.shadow_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.shadow_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )

                # --- Live Exit ---
                live_prot_id = self._active_prot_by_sink_sym.get(("live", sym))
                if (
                    ep.exit_reason == "PROTECTIVE" or ep.live_exit_mode == "PROTECTIVE_STOP"
                ) and live_prot_id is not None:
                    live_exit_px = ep.shadow_exit_px * (
                        ONE + Decimal(exit_side) * ep.protective_gap_bps / BPS_SCALE
                    )
                    st.live_prot_gap_bps = compute_protective_gap_bps(
                        exit_side, live_exit_px, ep.shadow_exit_px
                    )
                    live_exit_fill = self.live_sink.execute_fill(
                        client_order_id=live_prot_id,
                        fill_ns=ev_ns,
                        fill_px=live_exit_px,
                        fill_qty=st.live_open_qty,
                        liquidity_role=LiquidityRole.TAKER,
                        arrival_mid=ep.shadow_exit_px,
                        reference_px=ep.shadow_exit_px,
                        shadow_fill_px=ep.shadow_exit_px,
                    )
                    self.live_engine.on_fill(
                        live_exit_fill,
                        protective_gap_bps=st.live_prot_gap_bps,
                        receive_ns=ev_ns,
                    )
                    st.live_exit_fills.append(live_exit_fill)
                    st.live_open_qty = ZERO
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )
                else:
                    is_maker_exit = ep.live_exit_mode == "MAKER_FULL"
                    live_exit_px = ep.shadow_exit_px * (
                        ONE + Decimal(exit_side) * ep.live_exit_slippage_bps / BPS_SCALE
                    )
                    live_exit_sig = SignalIntent(
                        strategy_hash=ep.signal.strategy_hash,
                        signal_id=ep.signal.signal_id,
                        symbol=sym,
                        side=exit_side,
                        origin_ms=ep.signal.origin_ms,
                        feature_asof_ms=ep.signal.feature_asof_ms,
                        decision_ns=ev_ns - 5_000_000,
                        decision_reference_px=ep.shadow_exit_px,
                        decision_mark=ep.shadow_exit_px,
                        requested_risk_usdt=ZERO,
                        target_qty=st.live_open_qty,
                        stop_px=ZERO,
                        exit_policy_id=ep.signal.exit_policy_id,
                        sizing_policy_hash=ep.signal.sizing_policy_hash,
                        intent_kind=IntentKind.EXIT,
                        order_type=OrderType.LIMIT_POST_ONLY if is_maker_exit else OrderType.MARKET,
                        tif=TimeInForce.GTX if is_maker_exit else TimeInForce.IOC,
                        reduce_only=True,
                        data_domain=ep.signal.data_domain,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                    )
                    ex_adm = self.live_engine.admit_and_reserve_order(
                        signal=live_exit_sig,
                        filter_spec=flt,
                        now_ns=ev_ns - 5_000_000,
                        pair_id=bundle.pair_id,
                        child_seq=0,
                    )
                    assert ex_adm.admitted and ex_adm.order_request and ex_adm.client_order_id
                    self.live_engine.mark_submitted(
                        ex_adm.client_order_id, submit_ns=ev_ns - 4_000_000
                    )
                    ex_ack = self.live_sink.submit_order(ex_adm.order_request)
                    self.live_engine.on_order_ack(
                        ex_adm.client_order_id,
                        ack_ns=ex_ack["exchange_event_ns"] + 500_000,
                        exchange_event_ns=ex_ack["exchange_event_ns"],
                    )
                    live_exit_fill = self.live_sink.execute_fill(
                        client_order_id=ex_adm.client_order_id,
                        fill_ns=ev_ns,
                        fill_px=live_exit_px,
                        fill_qty=st.live_open_qty,
                        liquidity_role=LiquidityRole.MAKER
                        if is_maker_exit
                        else LiquidityRole.TAKER,
                        arrival_mid=ep.shadow_exit_px,
                        reference_px=ep.shadow_exit_px,
                        shadow_fill_px=ep.shadow_exit_px,
                    )
                    self.live_engine.on_fill(live_exit_fill, receive_ns=ev_ns)
                    st.live_exit_fills.append(live_exit_fill)
                    st.live_open_qty = ZERO
                    self._sync_symbol_protection(
                        sink_name="live",
                        engine=self.live_engine,
                        sink=self.live_sink,
                        base_signal=ep.signal,
                        pair_id=bundle.pair_id,
                        parent_intent_id=bundle.synthetic_live_plan.intent_id,
                        flt=flt,
                        now_ns=ev_ns + 1_000_000,
                    )

                if st in active_by_sym[sym]:
                    active_by_sym[sym].remove(st)

                # Exact per-episode PnL attribution (immune to overlapping trades!)
                shd_all = (*st.shd_entry_fills, *st.shd_exit_fills)
                shd_gross = sum((-Decimal(f.side) * f.fill_qty * f.fill_px for f in shd_all), ZERO)
                shd_fees = sum((f.fee_usdt for f in shd_all), ZERO)

                live_all = (*st.live_entry_fills, *st.live_exit_fills)
                live_gross = sum(
                    (-Decimal(f.side) * f.fill_qty * f.fill_px for f in live_all), ZERO
                )
                live_fees = sum((f.fee_usdt for f in live_all), ZERO)

                live_entry_qty = sum((f.fill_qty for f in st.live_entry_fills), ZERO)
                live_entry_vwap = (
                    sum((f.fill_px * f.fill_qty for f in st.live_entry_fills), ZERO)
                    / live_entry_qty
                )
                live_exit_qty = sum((f.fill_qty for f in st.live_exit_fills), ZERO)
                live_exit_vwap = (
                    sum((f.fill_px * f.fill_qty for f in st.live_exit_fills), ZERO) / live_exit_qty
                )

                lift = compute_execution_lift(
                    observed=PairedPnLDecomposition(
                        pair_id=bundle.pair_id,
                        sink=ExecutionSinkKind.SYNTHETIC_LIVE.value,
                        gross_price_pnl_usdt=live_gross,
                        fees_usdt=live_fees,
                        funding_usdt=st.live_funding,
                        adverse_selection_diagnostic_bps=st.as_diag_bps,
                    ),
                    shadow=PairedPnLDecomposition(
                        pair_id=bundle.pair_id,
                        sink=ExecutionSinkKind.SHADOW_SIM.value,
                        gross_price_pnl_usdt=shd_gross,
                        fees_usdt=shd_fees,
                        funding_usdt=st.shd_funding,
                        adverse_selection_diagnostic_bps=None,
                    ),
                )

                report = PairedEpisodeReport(
                    pair_id=bundle.pair_id,
                    signal_id=bundle.signal_id,
                    symbol=sym,
                    side=ep.signal.side,
                    origin_ms=ep.signal.origin_ms,
                    exit_reason=ep.exit_reason,
                    live_entry_mode=ep.live_entry_mode,
                    live_exit_mode=ep.live_exit_mode,
                    shadow_qty=st.shd_qty,
                    live_qty=live_entry_qty,
                    shadow_entry_vwap=ep.shadow_entry_px,
                    live_entry_vwap=live_entry_vwap,
                    shadow_exit_vwap=ep.shadow_exit_px,
                    live_exit_vwap=live_exit_vwap,
                    live_entry_slippage_bps=compute_realized_slippage_bps(
                        ep.signal.side, live_entry_vwap, ref_px
                    ),
                    shadow_entry_slippage_bps=compute_realized_slippage_bps(
                        ep.signal.side, ep.shadow_entry_px, ref_px
                    ),
                    live_protective_gap_bps=st.live_prot_gap_bps,
                    execution_lift=lift,
                    markout_source=ep.markout_source,
                )
                batch_reports.append(report)
                self.episode_reports.append(report)

        batch_reports.sort(key=lambda r: (r.origin_ms, r.signal_id))
        self.episode_reports.sort(key=lambda r: (r.origin_ms, r.signal_id))
        return batch_reports

    @exact_decimal
    def execute_paired_episode(self, ep: PairedDemoEpisode) -> PairedEpisodeReport | None:
        """Atomically pair one ``SignalIntent`` and execute independently in Live and Shadow."""
        reports = self.execute_paired_episodes([ep])
        return reports[0] if reports else None

    @exact_decimal
    def summarize_report(self) -> dict[str, Any]:
        """Aggregate Spec 3.3 metrics, lineage reconstruction, and reconciliation audit."""
        self.assert_state_isolation()
        live_lineage = self.live_engine.ledger.verify_lineage()
        shadow_lineage = self.shadow_engine.ledger.verify_lineage()
        maker_metrics = compute_maker_fill_metrics(self.maker_outcomes)
        timeout_cost_bps = (
            compute_timeout_cost_bps(
                self.timeout_fallback_legs, self.total_post_only_requested_notional
            )
            if self.total_post_only_requested_notional > ZERO
            else ZERO
        )
        n = len(self.episode_reports)
        n_dec = Decimal(max(1, n))
        mean_live_slip = (
            sum((r.live_entry_slippage_bps for r in self.episode_reports), ZERO) / n_dec
        )
        mean_shadow_slip = (
            sum((r.shadow_entry_slippage_bps for r in self.episode_reports), ZERO) / n_dec
        )
        prot_gaps = [
            r.live_protective_gap_bps
            for r in self.episode_reports
            if r.live_protective_gap_bps is not None
        ]
        mean_prot_gap = sum(prot_gaps, ZERO) / Decimal(len(prot_gaps)) if prot_gaps else ZERO
        valid_markouts_by_h: dict[int, list[Decimal]] = defaultdict(list)
        invalid_5m_sub_bar_count = 0
        for mo in self.live_engine.ledger.markout_events:
            if (
                mo.source == "BAR_5M"
                and mo.horizon_ms < 300_000
                and not mo.valid
                and mo.mid_px is None
            ):
                invalid_5m_sub_bar_count += 1
            if mo.valid and mo.adverse_selection_bps is not None:
                valid_markouts_by_h[mo.horizon_ms].append(mo.adverse_selection_bps)

        mean_as_by_horizon = {
            str(h_ms): (str(sum(vals, ZERO) / Decimal(len(vals))) if vals else None)
            for h_ms, vals in sorted(valid_markouts_by_h.items())
        }

        total_live_net = sum(
            (r.execution_lift.observed_net_pnl_usdt for r in self.episode_reports), ZERO
        )
        total_shadow_net = sum(
            (r.execution_lift.shadow_net_pnl_usdt for r in self.episode_reports), ZERO
        )
        total_lift = sum((r.execution_lift.execution_lift_usdt for r in self.episode_reports), ZERO)
        total_delta_gross = sum(
            (r.execution_lift.delta_gross_price_pnl_usdt for r in self.episode_reports), ZERO
        )
        total_delta_fees = sum(
            (r.execution_lift.delta_fees_usdt for r in self.episode_reports), ZERO
        )
        total_delta_funding = sum(
            (r.execution_lift.delta_funding_usdt for r in self.episode_reports), ZERO
        )
        all_double_count_ok = all(
            r.execution_lift.double_count_guard_passed for r in self.episode_reports
        )
        # Verify exact ledger cash conservation vs episode sum + independent ledger reconstruction
        live_ledger_net = self.live_engine.cash - self.initial_cash
        shadow_ledger_net = self.shadow_engine.cash - self.initial_cash
        live_cons = self.live_engine.verify_ledger_conservation(
            now_ns=self.live_engine._last_processing_ns, halt_on_violation=False
        )
        shadow_cons = self.shadow_engine.verify_ledger_conservation(
            now_ns=self.shadow_engine._last_processing_ns, halt_on_violation=False
        )
        live_ordering = self.live_engine.ledger.verify_event_ordering()
        shadow_ordering = self.shadow_engine.ledger.verify_event_ordering()

        return {
            "schema": "r22.v21.exec_lab.paired_execution_report.v1",
            "run_id": self.run_id,
            "trade_mode": TradeMode.DISABLED.value,
            "holdout_cutoff_ms": DEV_CUTOFF_MS,
            "paired_episodes_count": n,
            "overlapping_episode_pairs_processed": self.overlapping_episode_pairs_processed,
            "symbols_covered": sorted({r.symbol for r in self.episode_reports}),
            "min_origin_ms": min((r.origin_ms for r in self.episode_reports), default=None),
            "max_origin_ms": max((r.origin_ms for r in self.episode_reports), default=None),
            "state_isolation_exec09_verified": True,
            "execution_quality_summary": {
                "mean_live_entry_slippage_bps": str(mean_live_slip),
                "mean_shadow_entry_slippage_bps": str(mean_shadow_slip),
                "maker_fill_metrics": maker_metrics.as_dict(),
                "timeout_cost_bps": str(timeout_cost_bps),
                "protective_stop_count": len(prot_gaps),
                "mean_protective_gap_bps": str(mean_prot_gap),
                "mean_adverse_selection_diagnostic_bps_by_horizon_ms": mean_as_by_horizon,
                "bar_5m_sub_bar_null_non_interpolated_count": invalid_5m_sub_bar_count,
            },
            "execution_lift_accounting": {
                "total_observed_net_pnl_usdt": str(total_live_net),
                "total_shadow_net_pnl_usdt": str(total_shadow_net),
                "total_execution_lift_usdt": str(total_lift),
                "delta_gross_price_pnl_usdt": str(total_delta_gross),
                "delta_fees_usdt": str(total_delta_fees),
                "delta_funding_usdt": str(total_delta_funding),
                "live_ledger_net_pnl_usdt": str(live_ledger_net),
                "shadow_ledger_net_pnl_usdt": str(shadow_ledger_net),
                "live_cash_conservation_diff": str(self.live_engine.cash_conservation_diff()),
                "shadow_cash_conservation_diff": str(self.shadow_engine.cash_conservation_diff()),
                "independent_ledger_conservation_passed": (
                    live_cons.conserved and shadow_cons.conserved
                ),
                "live_independent_conservation": live_cons.as_dict(),
                "shadow_independent_conservation": shadow_cons.as_dict(),
                "exact_lift_reconciles": (
                    total_live_net - total_shadow_net == total_lift
                    and live_ledger_net == total_live_net
                    and shadow_ledger_net == total_shadow_net
                    and live_cons.conserved
                    and shadow_cons.conserved
                    and all_double_count_ok
                ),
            },
            "event_ordering_audit": {
                "synthetic_live": live_ordering,
                "shadow_sim": shadow_ordering,
                "all_local_processing_monotonic": (
                    live_ordering["local_processing_monotonic"]
                    and shadow_ordering["local_processing_monotonic"]
                ),
            },
            "lineage_audit": {
                "synthetic_live": live_lineage.as_dict(),
                "shadow_sim": shadow_lineage.as_dict(),
                "all_lineage_100pct_reconstructed": (
                    live_lineage.lineage_complete and shadow_lineage.lineage_complete
                ),
            },
            "reconciliation_checkpoints": self.reconciliation_checkpoints,
            "episodes": [r.as_dict() for r in self.episode_reports],
        }


# ---------------------------------------------------------------------------
# Read-Only DEV Sleeve A Origins Loader (Strictly < 2026-05-01 UTC)
# ---------------------------------------------------------------------------


def load_dev_sleeve_a_demo_episodes(
    evidence_dir: Path = DEFAULT_WAVE1_EVIDENCE_DIR,
    *,
    per_symbol_limit: int = 15,
    initial_nav_reference: Decimal = Decimal("10000"),
    risk_fraction: Decimal = Decimal("0.0175"),
) -> list[PairedDemoEpisode]:
    """Load a balanced representative DEV Sleeve A slice (< 2026-05-01 UTC) from Wave 1 parquet."""
    import pyarrow.parquet as pq  # optional glue strictly inside adapters.py

    origins_path = evidence_dir / "origins.parquet"
    diag_path = evidence_dir / "path_diagnostics.parquet"
    if not origins_path.exists() or not diag_path.exists():
        raise ExecLabError(f"Missing Wave 1 parquet inputs under {evidence_dir}")

    origins_rows = pq.read_table(origins_path).to_pylist()
    diag_rows = pq.read_table(diag_path).to_pylist()

    # Index FROZEN + ADVERSE_PROXY diagnostics by origin_id
    diag_by_oid: dict[str, dict[str, Any]] = {}
    for row in diag_rows:
        if row["cost_profile"] == "ADVERSE_PROXY" and row["path_kind"] == "FROZEN":
            diag_by_oid[row["origin_id"]] = row

    by_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in origins_rows:
        origin_ms = int(row["origin_ms"])
        # Strict Spec 3.1 DEV domain guard (< 2026-05-01 UTC)
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=origin_ms)
        if row["origin_id"] not in diag_by_oid:
            continue
        drow = diag_by_oid[row["origin_id"]]
        res_ms = int(drow["resolution_ms"])
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=res_ms)
        by_sym[row["symbol"]].append({"origin": row, "diag": drow})

    selected: list[dict[str, Any]] = []
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        pool = sorted(by_sym[sym], key=lambda item: int(item["origin"]["origin_ms"]))
        if not pool:
            continue
        # Ensure representative mix of PROTECTIVE stops and evenly spaced DEV regimes
        prot = [p for p in pool if p["diag"]["exit_reason"] == "PROTECTIVE"]
        non_prot = [p for p in pool if p["diag"]["exit_reason"] != "PROTECTIVE"]
        chosen: list[dict[str, Any]] = []
        n_prot = min(3, len(prot), per_symbol_limit)
        if n_prot > 0:
            step_p = max(1, len(prot) // n_prot)
            chosen.extend(prot[i * step_p] for i in range(n_prot))
        rem = per_symbol_limit - len(chosen)
        if rem > 0 and non_prot:
            step_np = max(1, len(non_prot) // rem)
            chosen.extend(non_prot[min(len(non_prot) - 1, i * step_np)] for i in range(rem))
        selected.extend(chosen[:per_symbol_limit])

    selected.sort(key=lambda item: (int(item["origin"]["origin_ms"]), item["origin"]["symbol"]))

    episodes: list[PairedDemoEpisode] = []
    modes = ("MAKER_FULL", "MAKER_PARTIAL_FALLBACK", "POST_ONLY_REJECT_FALLBACK")
    for idx, item in enumerate(selected):
        o = item["origin"]
        d = item["diag"]
        sym = str(o["symbol"])
        side = int(o["side"])
        origin_ms = int(o["origin_ms"])
        res_ms = int(d["resolution_ms"])
        ref_px = parse_decimal(o["signal_close"], name="signal_close")
        stop_px = parse_decimal(o["hard_stop"], name="hard_stop")
        exit_reason = str(d["exit_reason"])
        gross_r = Decimal(f"{float(d['gross_r']):.6f}")

        unit_dist = abs(ref_px - stop_px)
        # Shadow pays 5 bp half-spread/impact on entry & exit (matches ADVERSE_PROXY impact)
        shadow_entry_px = ref_px * (ONE + Decimal(side) * Decimal("5") / BPS_SCALE)
        raw_exit_px = shadow_entry_px + Decimal(side) * gross_r * unit_dist
        if raw_exit_px <= ZERO:
            raw_exit_px = stop_px
        shadow_exit_px = (
            stop_px if exit_reason == "PROTECTIVE" else raw_exit_px.quantize(Decimal("0.01"))
        )

        entry_mode = modes[idx % len(modes)]
        exit_mode = (
            "PROTECTIVE_STOP"
            if exit_reason == "PROTECTIVE"
            else ("MAKER_FULL" if idx % 2 == 0 else "TAKER_EXIT")
        )
        # Alternate TICK_QUOTE vs BAR_5M to exercise BOTH <=1s tick markouts & 5m sub-bar None
        markout_source = "TICK_QUOTE" if idx % 3 != 2 else "BAR_5M"
        # Deterministic realistic adverse selection drift (in bps along trade direction)
        drift_60 = Decimal("-1.5") if entry_mode == "MAKER_FULL" else Decimal("0.8")
        drift_300 = Decimal("-2.2") if entry_mode == "MAKER_FULL" else Decimal("1.4")
        drift_900 = Decimal("3.5") if gross_r > ZERO else Decimal("-4.0")
        drift_3600 = Decimal("8.0") if gross_r > ZERO else Decimal("-7.5")

        # Include an 8h funding settlement when hold spans >= 8h
        fund_ms: int | None = None
        fund_rate: Decimal | None = None
        if res_ms - origin_ms >= 28_800_000:
            fund_ms = ((origin_ms // 28_800_000) + 1) * 28_800_000
            if fund_ms < res_ms:
                fund_rate = Decimal("0.0001")
            else:
                fund_ms = None

        budget = initial_nav_reference * risk_fraction
        raw_target_qty = budget / unit_dist if unit_dist > ZERO else ZERO
        sig = SignalIntent(
            strategy_hash=DEMO_STRATEGY_HASH,
            signal_id=str(o["origin_id"]),
            symbol=sym,
            side=side,
            origin_ms=origin_ms,
            feature_asof_ms=origin_ms,
            decision_reference_px=ref_px,
            decision_bid=ref_px * Decimal("0.9999"),
            decision_ask=ref_px * Decimal("1.0001"),
            decision_mid=ref_px,
            decision_mark=ref_px,
            requested_risk_usdt=budget,
            target_qty=raw_target_qty,
            stop_px=stop_px,
            exit_policy_id=str(o["exit_policy"]),
            sizing_policy_hash=DEMO_SIZING_HASH,
            intent_kind=IntentKind.ENTRY,
            order_type=OrderType.LIMIT_POST_ONLY,
            tif=TimeInForce.GTX,
            reduce_only=False,
            data_domain=DataDomain.DEV_REPLAY,
        )
        episodes.append(
            PairedDemoEpisode(
                signal=sig,
                exit_reason=exit_reason,
                resolution_ms=res_ms,
                shadow_entry_px=shadow_entry_px,
                shadow_exit_px=shadow_exit_px,
                live_entry_mode=entry_mode,
                live_maker_fraction=Decimal("0.45"),
                live_maker_price_improve_bps=Decimal("1.5"),
                live_fallback_slippage_bps=Decimal("4.0"),
                live_exit_mode=exit_mode,
                live_exit_slippage_bps=Decimal("-1.0")
                if exit_mode == "MAKER_FULL"
                else Decimal("3.0"),
                protective_gap_bps=Decimal("8.5") if exit_reason == "PROTECTIVE" else ZERO,
                funding_rate=fund_rate,
                funding_settlement_ms=fund_ms,
                markout_source=markout_source,
                markout_drifts_bps={
                    60_000: drift_60,
                    300_000: drift_300,
                    900_000: drift_900,
                    3_600_000: drift_3600,
                },
            )
        )
    return episodes


def build_synthetic_paired_demo_episodes(n_episodes: int = 12) -> list[PairedDemoEpisode]:
    """Pure-synthetic fallback paired episodes (zero external files needed for unit tests)."""
    base_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z (< DEV_CUTOFF_MS)
    specs = (
        ("BTCUSDT", Decimal("95000"), Decimal("0.0273")),
        ("ETHUSDT", Decimal("2800"), Decimal("0.0288")),
        ("SOLUSDT", Decimal("150"), Decimal("0.0336")),
    )
    modes = ("MAKER_FULL", "MAKER_PARTIAL_FALLBACK", "POST_ONLY_REJECT_FALLBACK")
    out: list[PairedDemoEpisode] = []
    for i in range(n_episodes):
        sym, ref_px, stop_pct = specs[i % 3]
        side = 1 if i % 2 == 0 else -1
        origin_ms = base_ms + i * 28_800_000
        res_ms = origin_ms + 43_200_000  # 12h
        stop_px = (ref_px * (ONE - Decimal(side) * stop_pct)).quantize(Decimal("0.10"))
        exit_reason = "PROTECTIVE" if i % 4 == 3 else ("TIME" if i % 2 == 0 else "X3_INVAL_4H")
        shd_entry = ref_px * (ONE + Decimal(side) * Decimal("5") / BPS_SCALE)
        move_r = (
            Decimal("-1")
            if exit_reason == "PROTECTIVE"
            else (Decimal("1.4") if exit_reason == "TIME" else Decimal("-0.3"))
        )
        shd_exit = (
            stop_px
            if exit_reason == "PROTECTIVE"
            else (shd_entry + Decimal(side) * move_r * abs(ref_px - stop_px)).quantize(
                Decimal("0.10")
            )
        )
        sig = SignalIntent(
            strategy_hash=DEMO_STRATEGY_HASH,
            signal_id=f"syn_sig_{i:04d}",
            symbol=sym,
            side=side,
            origin_ms=origin_ms,
            feature_asof_ms=origin_ms,
            decision_reference_px=ref_px,
            decision_mid=ref_px,
            decision_mark=ref_px,
            requested_risk_usdt=Decimal("175"),
            target_qty=Decimal("175") / abs(ref_px - stop_px),
            stop_px=stop_px,
            exit_policy_id="X3@24H",
            sizing_policy_hash=DEMO_SIZING_HASH,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
        )
        out.append(
            PairedDemoEpisode(
                signal=sig,
                exit_reason=exit_reason,
                resolution_ms=res_ms,
                shadow_entry_px=shd_entry,
                shadow_exit_px=shd_exit,
                live_entry_mode=modes[i % 3],
                live_maker_fraction=Decimal("0.45"),
                live_maker_price_improve_bps=Decimal("1.5"),
                live_fallback_slippage_bps=Decimal("4.0"),
                live_exit_mode="PROTECTIVE_STOP" if exit_reason == "PROTECTIVE" else "MAKER_FULL",
                live_exit_slippage_bps=Decimal("-1.0"),
                protective_gap_bps=Decimal("8.5") if exit_reason == "PROTECTIVE" else ZERO,
                funding_rate=Decimal("0.0001"),
                funding_settlement_ms=origin_ms + 28_800_000,
                markout_source="TICK_QUOTE" if i % 2 == 0 else "BAR_5M",
                markout_drifts_bps={
                    60_000: Decimal("-1.5"),
                    300_000: Decimal("-2.0"),
                    900_000: Decimal("3.0"),
                    3_600_000: Decimal("6.0"),
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# Deterministic Synthetic Fault-Injection Matrix (Spec 3.6)
# ---------------------------------------------------------------------------


def _make_fault_signal(
    signal_id: str,
    *,
    symbol: str = "BTCUSDT",
    side: int = 1,
    ref_px: Decimal = Decimal("95000"),
    stop_px: Decimal = Decimal("92406.5"),
    risk_usdt: Decimal = Decimal("175"),
    origin_ms: int = 1_735_689_600_000,
    intent_kind: IntentKind = IntentKind.ENTRY,
    reduce_only: bool = False,
    target_qty: Decimal | None = None,
) -> SignalIntent:
    qty = (
        target_qty
        if target_qty is not None
        else (risk_usdt / abs(ref_px - stop_px) if stop_px > ZERO else Decimal("0.01"))
    )
    return SignalIntent(
        strategy_hash="fault_strat_v21",
        signal_id=signal_id,
        symbol=symbol,
        side=side,
        origin_ms=origin_ms,
        feature_asof_ms=origin_ms,
        decision_reference_px=ref_px,
        decision_mid=ref_px,
        decision_mark=ref_px,
        requested_risk_usdt=risk_usdt if intent_kind == IntentKind.ENTRY else ZERO,
        target_qty=qty,
        stop_px=stop_px,
        exit_policy_id="X3_PROT@72H",
        sizing_policy_hash="fault_sizing_v1",
        intent_kind=intent_kind,
        order_type=(
            OrderType.STOP_MARKET
            if intent_kind == IntentKind.PROTECTIVE_STOP
            else OrderType.LIMIT_POST_ONLY
        ),
        tif=TimeInForce.GTC if intent_kind == IntentKind.PROTECTIVE_STOP else TimeInForce.GTX,
        reduce_only=reduce_only,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
    )


def _new_ready_engine(
    run_id: str,
    *,
    initial_cash: Decimal = Decimal("10000"),
    jsonl_path: Path | None = None,
    t0_ns: int = 1_735_689_600_000_000_000,
) -> tuple[ExecutionSafetyEngine, SyntheticLiveSink]:
    from .ledger import ExecutionEventLedger

    sink = SyntheticLiveSink(initial_cash=initial_cash)
    ledger = ExecutionEventLedger(jsonl_path=jsonl_path)
    engine = ExecutionSafetyEngine(
        SafetyEngineConfig(
            run_id=run_id,
            sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            initial_cash=initial_cash,
            strategy_hash="fault_strat_v21",
            config_hash="fault_cfg_v1",
        ),
        ledger=ledger,
    )
    engine.bootstrap_and_reconcile(
        checkpoint_ns=t0_ns,
        observed_snapshot=sink.query_account_snapshot(checkpoint_ns=t0_ns),
    )
    return engine, sink


def run_synthetic_fault_matrix(scratch_dir: Path | None = None) -> dict[str, Any]:
    """Execute ALL Spec 3.6 deterministic fault scenarios and EXEC-01..EXEC-10 checks."""
    btc_flt = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    t0 = 1_735_689_600_000_000_000
    scenarios: list[dict[str, Any]] = []
    recovery_audits: list[dict[str, Any]] = []

    # --- 1. Duplicate ACK ---
    eng, sink = _new_ready_engine("fault_dup_ack", t0_ns=t0)
    sig = _make_fault_signal("sig_dup_ack")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    pend_before = eng.pending_entry_reservations()
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 20_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    pend_after = eng.pending_entry_reservations()
    scenarios.append(
        {
            "scenario_id": "FAULT_01_DUPLICATE_ACK",
            "invariants": ["EXEC-01", "EXEC-02"],
            "passed": (
                eng.duplicate_acks_ignored == 1
                and eng.orders[adm.client_order_id].state == OrderState.ACKNOWLEDGED
                and pend_before == pend_after
                and eng.ledger.verify_lineage().lineage_complete
            ),
            "account_state": eng.account_state.value,
            "order_state": eng.orders[adm.client_order_id].state.value,
            "duplicate_acks_ignored": eng.duplicate_acks_ignored,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 2. Duplicate Fill (EXEC-03 idempotency + tamper NAV mutation halt check) ---
    eng, sink = _new_ready_engine("fault_dup_fill", t0_ns=t0)
    sig = _make_fault_signal("sig_dup_fill")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    fill = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=t0 + 20_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    res1 = eng.on_fill(fill)
    nav_after_1 = eng.marked_nav({"BTCUSDT": Decimal("95000")})
    pos_after_1 = eng.positions["BTCUSDT"]
    res2 = eng.on_fill(fill)
    nav_after_2 = eng.marked_nav({"BTCUSDT": Decimal("95000")})
    pos_after_2 = eng.positions["BTCUSDT"]
    nav_guard_ok = eng.assert_duplicate_fill_no_nav_mutation(
        fill_id=fill.fill_id, pre_nav=nav_after_1, post_nav=nav_after_2, event_ns=t0 + 30_000
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_02_DUPLICATE_FILL",
            "invariants": ["EXEC-03"],
            "passed": (
                res1.booked
                and not res2.booked
                and res2.duplicate
                and eng.duplicate_fills_ignored == 1
                and nav_after_1 == nav_after_2
                and pos_after_1 == pos_after_2
                and nav_guard_ok
                and len(eng.ledger.fill_events) == 1
            ),
            "account_state": eng.account_state.value,
            "duplicate_fills_ignored": eng.duplicate_fills_ignored,
            "nav_unchanged": nav_after_1 == nav_after_2,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 3. Partial -> Cancel Race (EXEC-04 reservation retention + EXEC-05 residual protection) ---
    eng, sink = _new_ready_engine("fault_partial_cancel_race", t0_ns=t0)
    sig = _make_fault_signal("sig_pc_race")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    orig_qty = adm.order_request.qty
    part1_qty = Decimal("0.020")
    part2_qty = Decimal("0.015")
    eng.mark_submitted(coid, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(coid, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"])
    f1 = sink.execute_fill(
        client_order_id=coid,
        fill_ns=t0 + 20_000,
        fill_px=Decimal("95000"),
        fill_qty=part1_qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    b1 = eng.on_fill(f1)
    # Unconfirmed protection immediately blocks new entries (EXEC-05)
    blocked_sig = _make_fault_signal(
        "sig_blocked_unprot", symbol="ETHUSDT", ref_px=Decimal("2800"), stop_px=Decimal("2700")
    )
    blk_adm = eng.admit_and_reserve_order(
        signal=blocked_sig,
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
        now_ns=t0 + 21_000,
    )
    # Place & confirm protective stop #1 for part1_qty
    prot1_sig = _make_fault_signal(
        "sig_pc_race",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=part1_qty,
    )
    p1_adm = eng.admit_and_reserve_order(
        signal=prot1_sig, filter_spec=btc_flt, now_ns=t0 + 22_000, child_seq=0
    )
    assert p1_adm.admitted and p1_adm.client_order_id and p1_adm.order_request
    eng.mark_submitted(p1_adm.client_order_id, submit_ns=t0 + 23_000)
    p1_ack = sink.submit_order(p1_adm.order_request)
    eng.on_order_ack(
        p1_adm.client_order_id, ack_ns=t0 + 24_000, exchange_event_ns=p1_ack["exchange_event_ns"]
    )

    # Request cancel on remaining entry -> CANCEL_PENDING MUST retain FULL remaining reservation (EXEC-04)
    eng.request_cancel(coid, cancel_request_ns=t0 + 30_000)
    _, pend_gross_cancel_pending, _, _ = eng.pending_entry_reservations()
    expected_rem_risk = (orig_qty - part1_qty) * eng.orders[coid].unit_risk
    # Late partial fill arrives during CANCEL_PENDING!
    f2 = sink.execute_fill(
        client_order_id=coid,
        fill_ns=t0 + 35_000,
        fill_px=Decimal("95000"),
        fill_qty=part2_qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    b2 = eng.on_fill(f2)
    # Upsize protective stop #2 covering part1+part2 BEFORE canceling stop #1
    prot2_sig = _make_fault_signal(
        "sig_pc_race",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=part1_qty + part2_qty,
    )
    p2_adm = eng.admit_and_reserve_order(
        signal=prot2_sig,
        filter_spec=btc_flt,
        now_ns=t0 + 36_000,
        child_seq=1,
        replaces_order_id=p1_adm.client_order_id,
    )
    assert p2_adm.admitted and p2_adm.client_order_id and p2_adm.order_request
    eng.mark_submitted(p2_adm.client_order_id, submit_ns=t0 + 37_000)
    p2_ack = sink.submit_order(p2_adm.order_request)
    eng.on_order_ack(
        p2_adm.client_order_id, ack_ns=t0 + 38_000, exchange_event_ns=p2_ack["exchange_event_ns"]
    )
    eng.request_cancel(p1_adm.client_order_id, cancel_request_ns=t0 + 39_000)
    p1_cack = sink.cancel_order(p1_adm.client_order_id, cancel_ns=t0 + 40_000)
    eng.on_cancel_ack(
        p1_adm.client_order_id,
        cancel_ack_ns=t0 + 41_000,
        exchange_event_ns=p1_cack["exchange_event_ns"],
    )

    # Now entry CANCEL_ACK confirms canceling remaining unfilled portion
    c_ack = sink.cancel_order(coid, cancel_ns=t0 + 45_000)
    eng.on_cancel_ack(coid, cancel_ack_ns=t0 + 46_000, exchange_event_ns=c_ack["exchange_event_ns"])
    _, pend_gross_after_cack, _, _ = eng.pending_entry_reservations()
    scenarios.append(
        {
            "scenario_id": "FAULT_03_PARTIAL_CANCEL_RACE",
            "invariants": ["EXEC-04", "EXEC-05"],
            "passed": (
                b1.uncovered_protection_qty == part1_qty
                and blk_adm.reject_code == RejectCode.PROTECTION_UNCONFIRMED
                and pend_gross_cancel_pending == expected_rem_risk
                and b2.remaining_position_qty == part1_qty + part2_qty
                and eng.confirmed_protection_qty("BTCUSDT") == part1_qty + part2_qty
                and eng.uncovered_protection_qty("BTCUSDT") == ZERO
                and eng.orders[coid].state == OrderState.CANCELED
                and pend_gross_after_cack == ZERO
            ),
            "account_state": eng.account_state.value,
            "final_position_qty": str(eng.positions["BTCUSDT"]),
            "confirmed_protection_qty": str(eng.confirmed_protection_qty("BTCUSDT")),
            "cancel_pending_retained_risk": str(pend_gross_cancel_pending),
            "post_cancel_ack_pending_risk": str(pend_gross_after_cack),
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 4. Disconnect + Late Fill + 7-Step Recovery (EXEC-07, EXEC-08) ---
    eng, sink = _new_ready_engine("fault_disconnect_late_fill", t0_ns=t0)
    sig = _make_fault_signal("sig_disc_late")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )

    eng.on_disconnect(event_ns=t0 + 20_000)
    # New entries blocked while disconnected (EXEC-07)
    blk_disc = eng.admit_and_reserve_order(
        signal=_make_fault_signal(
            "sig_disc_blocked", symbol="ETHUSDT", ref_px=Decimal("2800"), stop_px=Decimal("2700")
        ),
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
        now_ns=t0 + 25_000,
    )
    # Fill occurs on exchange while disconnected!
    sink.connection_epoch += 1
    sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=t0 + 30_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    # First recovery books late fill & detects uncovered protection -> enters REDUCE_ONLY!
    rec1 = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=t0 + 40_000))
    # Place & confirm protective stop on discovered late position
    prot_disc_sig = _make_fault_signal(
        "sig_disc_late",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=adm.order_request.qty,
    )
    pd_adm = eng.admit_and_reserve_order(
        signal=prot_disc_sig, filter_spec=btc_flt, now_ns=t0 + 45_000, child_seq=0
    )
    assert pd_adm.admitted and pd_adm.client_order_id and pd_adm.order_request
    eng.mark_submitted(pd_adm.client_order_id, submit_ns=t0 + 46_000)
    pd_ack = sink.submit_order(pd_adm.order_request)
    eng.on_order_ack(
        pd_adm.client_order_id, ack_ns=t0 + 47_000, exchange_event_ns=pd_ack["exchange_event_ns"]
    )
    # Second recovery verifies zero diffs & confirmed protection -> READY!
    rec2 = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=t0 + 50_000))
    recovery_audits.append(
        {
            "scenario_id": "FAULT_04_DISCONNECT_LATE_FILL",
            "pre_protection_recovery": rec1.as_dict(),
            "post_protection_recovery": rec2.as_dict(),
        }
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_04_DISCONNECT_LATE_FILL",
            "invariants": ["EXEC-05", "EXEC-07", "EXEC-08"],
            "passed": (
                blk_disc.reject_code == RejectCode.STATE_BLOCKED
                and rec1.late_fills_booked == 1
                and rec1.final_account_state == AccountState.REDUCE_ONLY
                and rec1.uncovered_protection_qty == adm.order_request.qty
                and rec2.zero_diff
                and rec2.final_account_state == AccountState.READY
                and len(rec2.steps) == 7
            ),
            "account_state": eng.account_state.value,
            "late_fills_booked": rec1.late_fills_booked,
            "zero_diff_after_recovery": rec2.zero_diff,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 5. Process Restart Recovery from Append-Only JSONL (EXEC-08 7-step) ---
    with tempfile.TemporaryDirectory(prefix="exec_lab_restart_") as tmp_dir:
        base_dir = scratch_dir if scratch_dir is not None else Path(tmp_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        jsonl_path = base_dir / "restart_recovery_ledger.jsonl"
        if jsonl_path.exists():
            jsonl_path.unlink()

        eng1, sink = _new_ready_engine("fault_restart", jsonl_path=jsonl_path, t0_ns=t0)
        sig = _make_fault_signal("sig_restart")
        adm = eng1.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
        assert adm.admitted and adm.client_order_id and adm.order_request
        eng1.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
        ack = sink.submit_order(adm.order_request)
        eng1.on_order_ack(
            adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
        )
        f_pre = sink.execute_fill(
            client_order_id=adm.client_order_id,
            fill_ns=t0 + 20_000,
            fill_px=Decimal("95000"),
            fill_qty=adm.order_request.qty,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("95000"),
        )
        eng1.on_fill(f_pre)
        prot_r_sig = _make_fault_signal(
            "sig_restart",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=adm.order_request.qty,
        )
        pr_adm = eng1.admit_and_reserve_order(
            signal=prot_r_sig, filter_spec=btc_flt, now_ns=t0 + 22_000, child_seq=0
        )
        assert pr_adm.admitted and pr_adm.client_order_id and pr_adm.order_request
        eng1.mark_submitted(pr_adm.client_order_id, submit_ns=t0 + 23_000)
        pr_ack = sink.submit_order(pr_adm.order_request)
        eng1.on_order_ack(
            pr_adm.client_order_id,
            ack_ns=t0 + 24_000,
            exchange_event_ns=pr_ack["exchange_event_ns"],
        )

        # Simulate process crash + funding settlement occurring while offline
        sink.connection_epoch += 1
        sink.settle_funding(
            settlement_id="fun_restart_offline_1",
            symbol="BTCUSDT",
            settlement_ns=t0 + 50_000,
            funding_rate=Decimal("0.0001"),
            mark_px=Decimal("95000"),
            mark_available_ns=t0 + 49_000,
        )

        # Boot brand-new process from JSONL ledger and run 7-step EXEC-08 recovery
        eng2 = ExecutionSafetyEngine.restore_from_jsonl(eng1.config, jsonl_path)
        rec_restart = eng2.run_restart_recovery(
            sink.query_account_snapshot(checkpoint_ns=t0 + 60_000)
        )
        recovery_audits.append(
            {
                "scenario_id": "FAULT_05_PROCESS_RESTART_RECOVERY",
                "recovery": rec_restart.as_dict(),
            }
        )
        scenarios.append(
            {
                "scenario_id": "FAULT_05_PROCESS_RESTART_RECOVERY",
                "invariants": ["EXEC-03", "EXEC-08"],
                "passed": (
                    len(rec_restart.steps) == 7
                    and all(step.passed for step in rec_restart.steps)
                    and rec_restart.duplicate_fills_skipped == 1
                    and rec_restart.late_funding_booked == 1
                    and rec_restart.zero_diff
                    and rec_restart.final_account_state == AccountState.READY
                    and eng2.cash == sink.cash
                    and eng2.positions["BTCUSDT"] == sink.positions["BTCUSDT"]
                    and eng2.ledger.verify_lineage().lineage_complete
                ),
                "account_state": eng2.account_state.value,
                "duplicate_fills_skipped": rec_restart.duplicate_fills_skipped,
                "late_funding_booked": rec_restart.late_funding_booked,
                "zero_diff": rec_restart.zero_diff,
                "ledger_sha256": eng2.ledger.digest(),
            }
        )

    # --- 6. Protection Update Failure (EXEC-05: NO NAKED GAP!) ---
    eng, sink = _new_ready_engine("fault_prot_update_fail", t0_ns=t0)
    sig = _make_fault_signal("sig_prot_fail")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    p1_qty = Decimal("0.030")
    p2_qty = adm.order_request.qty - p1_qty
    f1 = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=t0 + 20_000,
        fill_px=Decimal("95000"),
        fill_qty=p1_qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f1)
    # Place & confirm stop #1 covering p1_qty
    prot1_sig = _make_fault_signal(
        "sig_prot_fail",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=p1_qty,
    )
    p1_adm = eng.admit_and_reserve_order(
        signal=prot1_sig, filter_spec=btc_flt, now_ns=t0 + 21_000, child_seq=0
    )
    assert p1_adm.admitted and p1_adm.client_order_id and p1_adm.order_request
    eng.mark_submitted(p1_adm.client_order_id, submit_ns=t0 + 22_000)
    p1_ack = sink.submit_order(p1_adm.order_request)
    eng.on_order_ack(
        p1_adm.client_order_id, ack_ns=t0 + 23_000, exchange_event_ns=p1_ack["exchange_event_ns"]
    )

    # Verify canceling stop #1 before replacement is FORBIDDEN (no naked gap!)
    naked_cancel_refused = False
    try:
        eng.request_cancel(p1_adm.client_order_id, cancel_request_ns=t0 + 24_000)
    except StateMachineViolationError:
        naked_cancel_refused = True

    # Incremental fill #2 arrives -> try to place replacement stop #2 covering full qty -> EXCHANGE REJECTS!
    f2 = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=t0 + 30_000,
        fill_px=Decimal("95000"),
        fill_qty=p2_qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f2)
    prot2_sig = _make_fault_signal(
        "sig_prot_fail",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=p1_qty + p2_qty,
    )
    p2_adm = eng.admit_and_reserve_order(
        signal=prot2_sig,
        filter_spec=btc_flt,
        now_ns=t0 + 31_000,
        child_seq=1,
        replaces_order_id=p1_adm.client_order_id,
    )
    assert p2_adm.admitted and p2_adm.client_order_id and p2_adm.order_request
    eng.mark_submitted(p2_adm.client_order_id, submit_ns=t0 + 32_000)
    p2_rej = sink.submit_order(p2_adm.order_request, reject_reason="EXCHANGE_STOP_UPDATE_REJECTED")
    eng.on_order_reject(
        p2_adm.client_order_id,
        event_ns=t0 + 33_000,
        reason="EXCHANGE_STOP_UPDATE_REJECTED",
        exchange_event_ns=p2_rej["exchange_event_ns"],
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_06_PROTECTION_UPDATE_FAILURE",
            "invariants": ["EXEC-05"],
            "passed": (
                naked_cancel_refused
                and eng.orders[p1_adm.client_order_id].state == OrderState.ACKNOWLEDGED
                and eng.confirmed_protection_qty("BTCUSDT") == p1_qty
                and eng.uncovered_protection_qty("BTCUSDT") == p2_qty
                and eng.account_state == AccountState.REDUCE_ONLY
                and len(eng.emergency_intents) == 1
                and eng.emergency_intents[0]["kind"] == IntentKind.EMERGENCY_REDUCE.value
                and eng.emergency_intents[0]["qty"] == str(p2_qty)
            ),
            "naked_cancel_refused": naked_cancel_refused,
            "existing_stop_preserved": eng.orders[p1_adm.client_order_id].state
            == OrderState.ACKNOWLEDGED,
            "account_state": eng.account_state.value,
            "emergency_intents": eng.emergency_intents,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 7. SUBMIT_UNKNOWN Handling (Never auto-resend; keep UNKNOWN until observed!) ---
    eng, sink = _new_ready_engine("fault_submit_unknown", t0_ns=t0)
    sig = _make_fault_signal("sig_sub_unk")
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=t0 + 2_000)
    eng.on_submit_unknown(coid, event_ns=t0 + 5_000, reason="NETWORK_ACK_TIMEOUT")

    resend_refused = False
    try:
        eng.mark_submitted(coid, submit_ns=t0 + 6_000, is_retry=True)
    except StateMachineViolationError:
        resend_refused = True

    replace_unknown_refused = False
    try:
        eng.admit_and_reserve_order(
            signal=sig,
            filter_spec=btc_flt,
            now_ns=t0 + 7_000,
            child_seq=1,
            replaces_order_id=coid,
        )
    except StateMachineViolationError:
        replace_unknown_refused = True

    # Recovery where exchange snapshot does NOT yet contain the order -> MUST stay SUBMIT_UNKNOWN!
    rec_still_unk = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=t0 + 10_000))
    # Now exchange reveals order actually landed & was acknowledged -> recovery resolves to READY!
    sink.submit_order(adm.order_request)
    rec_resolved = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=t0 + 20_000))
    recovery_audits.append(
        {
            "scenario_id": "FAULT_07_SUBMIT_UNKNOWN_HANDLING",
            "unresolved_recovery": rec_still_unk.as_dict(),
            "resolved_recovery": rec_resolved.as_dict(),
        }
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_07_SUBMIT_UNKNOWN_HANDLING",
            "invariants": ["EXEC-01", "EXEC-07", "EXEC-08"],
            "passed": (
                resend_refused
                and replace_unknown_refused
                and coid in rec_still_unk.unresolved_unknown_orders
                and rec_still_unk.final_account_state == AccountState.RECOVERY_REQUIRED
                and not rec_still_unk.zero_diff
                and rec_resolved.zero_diff
                and rec_resolved.final_account_state == AccountState.READY
                and eng.orders[coid].state == OrderState.ACKNOWLEDGED
            ),
            "resend_refused": resend_refused,
            "replace_unknown_refused": replace_unknown_refused,
            "kept_unknown_when_unobserved": coid in rec_still_unk.unresolved_unknown_orders,
            "resolved_to_ready_when_observed": rec_resolved.zero_diff,
            "account_state": eng.account_state.value,
            "outcome_summary": "RECOVERY_REQUIRED -> READY",
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 8. BELOW_MIN_NOTIONAL & LOT_DISTORTION_REJECT (Spec 3.5) ---
    min_not_eval = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("200"),
        reference_px=Decimal("95000"),
        mark_px=Decimal("95000"),
        stop_px=Decimal("95000") * (ONE - Decimal("0.0273")),
        requested_risk_usdt=Decimal("3.50"),
        granted_risk_usdt=Decimal("3.50"),
        filter_spec=BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    )
    dist_rej_eval = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("200"),
        reference_px=Decimal("105000"),
        mark_px=Decimal("105000"),
        stop_px=Decimal("105000") * (ONE - Decimal("0.0273")),
        requested_risk_usdt=Decimal("5.00"),
        granted_risk_usdt=Decimal("5.00"),
        filter_spec=BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_08_BELOW_MIN_NOTIONAL_AND_LOT_DISTORTION",
            "invariants": ["SPEC-3.5"],
            "passed": (
                min_not_eval.admission_status == AdmissionStatus.REJECTED
                and min_not_eval.reject_code == RejectCode.BELOW_MIN_NOTIONAL
                and dist_rej_eval.admission_status == AdmissionStatus.REJECTED
                and dist_rej_eval.reject_code == RejectCode.LOT_DISTORTION_REJECT
            ),
            "below_min_notional_eval": min_not_eval.as_dict(),
            "lot_distortion_eval": dist_rej_eval.as_dict(),
            "outcome_summary": "BELOW_MIN_NOTIONAL & LOT_DISTORTION_REJECT",
        }
    )

    # --- 9. 3.5% UTC Daily Loss Kill Switch (Spec 3.4) ---
    eng, sink = _new_ready_engine("fault_daily_loss", t0_ns=t0)
    sig = _make_fault_signal("sig_dloss_open", risk_usdt=Decimal("250"))
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=t0 + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=t0 + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=t0 + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    f_open = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=t0 + 20_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.TAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f_open)
    # Confirm protection on open BTC position
    prot_dl = _make_fault_signal(
        "sig_dloss_open",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=adm.order_request.qty,
    )
    pdl_adm = eng.admit_and_reserve_order(signal=prot_dl, filter_spec=btc_flt, now_ns=t0 + 21_000)
    assert pdl_adm.admitted and pdl_adm.client_order_id and pdl_adm.order_request
    eng.mark_submitted(pdl_adm.client_order_id, submit_ns=t0 + 22_000)
    pdl_ack = sink.submit_order(pdl_adm.order_request)
    eng.on_order_ack(
        pdl_adm.client_order_id, ack_ns=t0 + 23_000, exchange_event_ns=pdl_ack["exchange_event_ns"]
    )

    # Open a second working ETH entry order to verify kill switch cancels working new risk
    eth_sig = _make_fault_signal(
        "sig_dloss_eth",
        symbol="ETHUSDT",
        ref_px=Decimal("2800"),
        stop_px=Decimal("2720"),
        risk_usdt=Decimal("100"),
    )
    eth_adm = eng.admit_and_reserve_order(
        signal=eth_sig, filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"], now_ns=t0 + 25_000
    )
    assert eth_adm.admitted and eth_adm.client_order_id and eth_adm.order_request
    eng.mark_submitted(eth_adm.client_order_id, submit_ns=t0 + 26_000)
    e_ack = sink.submit_order(eth_adm.order_request)
    eng.on_order_ack(
        eth_adm.client_order_id, ack_ns=t0 + 27_000, exchange_event_ns=e_ack["exchange_event_ns"]
    )

    # BTC drops enough to produce >= 3.5% NAV daily loss (0.096 BTC * -$4000 = -$384 -> > 3.5% of 10k)
    ks = eng.evaluate_kill_switches(
        marks={"BTCUSDT": Decimal("91000"), "ETHUSDT": Decimal("2800")},
        now_ns=t0 + 40_000,
    )
    blk_after_dl = eng.admit_and_reserve_order(
        signal=_make_fault_signal(
            "sig_dloss_new",
            symbol="SOLUSDT",
            ref_px=Decimal("150"),
            stop_px=Decimal("145"),
            risk_usdt=Decimal("100"),
        ),
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["SOLUSDT"],
        now_ns=t0 + 45_000,
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_09_DAILY_LOSS_3_5PCT_KILL_SWITCH",
            "invariants": ["SPEC-3.4-KILL-SWITCH"],
            "passed": (
                "DAILY_LOSS_LIMIT_3_5PCT" in ks
                and eng.account_state == AccountState.REDUCE_ONLY
                and eng.orders[eth_adm.client_order_id].state == OrderState.CANCEL_PENDING
                and any(e["kind"] == IntentKind.FLATTEN.value for e in eng.emergency_intents)
                and blk_after_dl.reject_code == RejectCode.STATE_BLOCKED
            ),
            "triggered_switches": ks,
            "account_state": eng.account_state.value,
            "working_entry_state": eng.orders[eth_adm.client_order_id].state.value,
            "emergency_intents": eng.emergency_intents,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 10. Ledger Non-Conservation Halt + Midnight Rollover Must NEVER Clear ---
    eng, sink = _new_ready_engine("fault_ledger_noncons", t0_ns=t0)
    # Inject artificial cash drift breaking ledger conservation
    eng.cash += Decimal("12.34")
    ks_halt = eng.evaluate_kill_switches(marks={"BTCUSDT": Decimal("95000")}, now_ns=t0 + 10_000)
    midnight_res = eng.on_utc_midnight_rollover(
        new_day_ns=t0 + 86_400_000_000_000,
        marks={"BTCUSDT": Decimal("95000")},
    )
    rec_halted = eng.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=t0 + 86_400_010_000_000)
    )
    recovery_audits.append(
        {
            "scenario_id": "FAULT_10_LEDGER_NON_CONSERVATION_HALT",
            "halted_recovery": rec_halted.as_dict(),
        }
    )
    scenarios.append(
        {
            "scenario_id": "FAULT_10_LEDGER_NON_CONSERVATION_HALT",
            "invariants": ["SPEC-3.4-HALT-NON-AUTO-CLEAR"],
            "passed": (
                "LEDGER_NON_CONSERVATION" in ks_halt
                and eng.account_state == AccountState.HALTED
                and midnight_res["account_state"] == AccountState.HALTED.value
                and not midnight_res["cleared_daily_loss"]
                and "LEDGER_NON_CONSERVATION" in midnight_res["preserved_block_reasons"]
                and not rec_halted.zero_diff
                and rec_halted.final_account_state == AccountState.HALTED
            ),
            "account_state": eng.account_state.value,
            "midnight_rollover": midnight_res,
            "ledger_sha256": eng.ledger.digest(),
        }
    )

    # --- 11. TRADE_MODE=DISABLED LIVE Sink Refusal (EXEC-10) ---
    live_cls_refused = False
    live_factory_refused = False
    live_engine_refused = False
    try:
        LiveExecutionSinkContract()  # type: ignore[abstract]
    except (ExecutionDisabledError, TypeError):
        live_cls_refused = True
    try:
        create_execution_sink(
            ExecutionSinkKind.LIVE, initial_cash=Decimal("1000"), trade_mode="DISABLED"
        )
    except ExecutionDisabledError:
        live_factory_refused = True
    try:
        SafetyEngineConfig(
            run_id="live_forbidden",
            sink=ExecutionSinkKind.LIVE,
            initial_cash=Decimal("1000"),
            strategy_hash="s",
            config_hash="c",
            trade_mode="DISABLED",
        )
    except ExecutionDisabledError:
        live_engine_refused = True
    scenarios.append(
        {
            "scenario_id": "FAULT_11_TRADE_MODE_DISABLED_LIVE_REFUSAL",
            "invariants": ["EXEC-10"],
            "passed": live_cls_refused and live_factory_refused and live_engine_refused,
            "live_contract_refused": live_cls_refused,
            "live_factory_refused": live_factory_refused,
            "live_engine_config_refused": live_engine_refused,
            "outcome_summary": "EXECUTION_DISABLED_REFUSED",
        }
    )

    # --- 12. EXEC-06 Reduce-Only No-Flip + EXEC-09 Dual-Sink Isolation + Domain Guards ---
    lab = DualSinkExecutionLab(run_id="fault_isolation")
    lab.bootstrap(checkpoint_ns=t0)
    # Halt live engine via cash drift; Shadow MUST remain READY & unaffected (EXEC-09)
    lab.live_engine.cash -= Decimal("1")
    lab.live_engine.verify_cash_conservation(now_ns=t0 + 1_000)
    shadow_still_ready = lab.shadow_engine.account_state == AccountState.READY
    # Test EXEC-06 reduce-only violation on Shadow (try EXIT with reduce_only=False on flat/open)
    ro_bad = lab.shadow_engine.admit_and_reserve_order(
        signal=_make_fault_signal(
            "sig_ro_bad",
            side=-1,
            intent_kind=IntentKind.EXIT,
            reduce_only=False,
            target_qty=Decimal("0.01"),
        ),
        filter_spec=btc_flt,
        now_ns=t0 + 2_000,
    )
    # Test SEALED_HOLDOUT and FORWARD_EXECUTION historical backfill rejection
    holdout_refused = False
    forward_backfill_refused = False
    try:
        validate_data_domain(DataDomain.SEALED_HOLDOUT)
    except PermissionError:
        holdout_refused = True
    try:
        validate_data_domain(
            DataDomain.FORWARD_EXECUTION,
            available_ms=1_735_689_600_000,
            is_historical_backfill=True,
        )
    except PermissionError:
        forward_backfill_refused = True

    scenarios.append(
        {
            "scenario_id": "FAULT_12_REDUCE_ONLY_ISOLATION_AND_DOMAIN_GUARDS",
            "invariants": ["EXEC-06", "EXEC-09", "SPEC-3.1-DOMAIN"],
            "passed": (
                lab.live_engine.account_state == AccountState.HALTED
                and shadow_still_ready
                and ro_bad.reject_code == RejectCode.REDUCE_ONLY_VIOLATION
                and holdout_refused
                and forward_backfill_refused
            ),
            "live_state": lab.live_engine.account_state.value,
            "shadow_state": lab.shadow_engine.account_state.value,
            "outcome_summary": "LIVE=HALTED / SHADOW=READY / RO_REJECTED",
            "reduce_only_reject_code": ro_bad.reject_code.value if ro_bad.reject_code else None,
            "sealed_holdout_refused": holdout_refused,
            "forward_backfill_refused": forward_backfill_refused,
        }
    )

    # Verify EXEC-01..EXEC-10 summary coverage
    exec_invariant_map = {
        "EXEC-01": make_client_order_id(
            "s", "sig", ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0
        )
        == make_client_order_id("s", "sig", ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0)
        and len(
            make_client_order_id("s", "sig", ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0)
        )
        == 30
        and all(s["passed"] for s in scenarios if "EXEC-01" in s["invariants"]),
        "EXEC-02": all(s["passed"] for s in scenarios if "EXEC-02" in s["invariants"]),
        "EXEC-03": all(s["passed"] for s in scenarios if "EXEC-03" in s["invariants"]),
        "EXEC-04": all(s["passed"] for s in scenarios if "EXEC-04" in s["invariants"]),
        "EXEC-05": all(s["passed"] for s in scenarios if "EXEC-05" in s["invariants"]),
        "EXEC-06": all(s["passed"] for s in scenarios if "EXEC-06" in s["invariants"]),
        "EXEC-07": all(s["passed"] for s in scenarios if "EXEC-07" in s["invariants"]),
        "EXEC-08": all(s["passed"] for s in scenarios if "EXEC-08" in s["invariants"]),
        "EXEC-09": all(s["passed"] for s in scenarios if "EXEC-09" in s["invariants"]),
        "EXEC-10": all(s["passed"] for s in scenarios if "EXEC-10" in s["invariants"]),
    }

    return {
        "schema": "r22.v21.exec_lab.synthetic_fault_matrix.v1",
        "total_scenarios": len(scenarios),
        "passed_scenarios": sum(1 for s in scenarios if s["passed"]),
        "all_passed": all(s["passed"] for s in scenarios) and all(exec_invariant_map.values()),
        "exec_invariants_verified": exec_invariant_map,
        "scenarios": scenarios,
        "recovery_audits": recovery_audits,
        "matrix_sha256": sha256_canonical(scenarios),
    }
