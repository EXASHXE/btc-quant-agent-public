"""Pure-stdlib PortfolioRebalancer bridging ABI-V4 onto frozen ExecutionSafetyEngine.

100% pure Python stdlib (zero third-party imports, zero quant_research imports).
Does NOT mutate any file inside execution_kernel/.

Core execution invariants:
  - Strict ROUND_FLOOR onto real-time EffectiveFilterSpec (step_size, min_qty,
    min_notional * min_notional_buffer, live default 1.02) — NEVER rounds up,
    NEVER carries cross-bar residual debt, logs honest UNFILLABLE_SUPPRESSED telemetry.
  - Zero-tolerance max_gross_leverage <= 1.85 and max_leg_leverage <= 0.95.
  - Position shrink or direction flip submits REDUCE_ONLY exit BEFORE any opposite ENTRY.
  - Every open/resized position maintains venue-side PROTECTIVE_STOP (Algo-SL) via
    CatastropheStopSpecV2.compute_stop_price(...) satisfying EXEC-05: atomic replace
    (place & confirm new stop before canceling old stop; never loosen or uncover).
  - Persists restart-safe StrategyStateV2 (symbol="PORTFOLIO") checkpoint alongside
    ExecutionSafetyEngine ledger for EXEC-08 0-diff crash recovery.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from .execution_kernel import (
    BPS_SCALE,
    NS_PER_MS,
    ONE,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    DataDomain,
    EffectiveFilterSpec,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    FillEvent,
    FundingEvent,
    IntentEvent,
    IntentKind,
    LiquidityRole,
    MarkoutEvent,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderEvent,
    OrderState,
    OrderType,
    ReconciliationEvent,
    RiskStateEvent,
    SafetyEngineConfig,
    SignalIntent,
    SinkOrderRequest,
    TimeInForce,
    canonical_json,
    exact_decimal,
    floor_qty_to_grid,
    parse_decimal,
    quantize_stop_adverse,
    resolve_effective_filter,
)
from .manifest_loader import LoadedPortfolioPlugin
from .portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    ExecutionProfileSpecV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from .strategy_contracts import (
    DAY_MS,
    StrategyContractError,
    canonical_encode,
    canonical_sha256,
    require_contract,
    require_exact_int,
)
from .strategy_v2 import (
    CrossAssetFrameV2,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)

REBALANCER_CHECKPOINT_KIND = "PORTFOLIO_REBALANCER_V4"
REBALANCER_CHECKPOINT_SCHEMA = "QUANT_PORTFOLIO_REBALANCER_CHECKPOINT_V1"
DEFAULT_REBALANCE_IMPACT_BPS = Decimal("2.0")
_RISK_EPSILON = Decimal("0.000000000001")
_MAX_RECENT_SUPPRESSED = 250


@dataclass(frozen=True, slots=True)
class VenueOrderResult:
    """Deterministic venue acknowledgement + immediate fills (if market/taker)."""

    accepted: bool
    order_state: OrderState
    fills: tuple[ObservedFillRecord, ...] = ()
    reject_reason: str | None = None
    exchange_event_ns: int | None = None


@runtime_checkable
class RebalanceVenueAdapter(Protocol):
    """Minimal venue interface for PortfolioRebalancer order submission and cancellation."""

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult: ...

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool: ...


class SimulatedTakerVenue:
    """Independent deterministic offline taker + Algo-SL venue tracking its own book for EXEC-08."""

    def __init__(
        self,
        *,
        initial_cash: Decimal,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
        connection_epoch: int = 1,
    ) -> None:
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")
        self.impact_bps = parse_decimal(impact_bps, name="impact_bps")
        if self.impact_bps < ZERO:
            raise ValueError("impact_bps must be non-negative")
        self.connection_epoch = int(connection_epoch)
        self.cash: Decimal = self.initial_cash
        self.total_fees_usdt: Decimal = ZERO
        self.total_funding_usdt: Decimal = ZERO
        self.positions: dict[str, Decimal] = {}
        self.open_orders: dict[str, ObservedOrderSnapshot] = {}
        self.fills: list[ObservedFillRecord] = []
        self.funding_settlements: list[ObservedFundingRecord] = []
        self._fill_seq: int = 0

    @exact_decimal
    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult:
        ev_ns = request.submit_ns + 100
        if request.intent_kind == IntentKind.PROTECTIVE_STOP:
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
            return VenueOrderResult(
                accepted=True,
                order_state=OrderState.ACKNOWLEDGED,
                fills=(),
                exchange_event_ns=ev_ns,
            )

        # Market taker execution for ENTRY / EXIT / FLATTEN / EMERGENCY_REDUCE
        self._fill_seq += 1
        fill_px = ref_px * (ONE + Decimal(request.side) * self.impact_bps / BPS_SCALE)
        fee_usdt = request.qty * fill_px * filter_spec.taker_fee_bps / BPS_SCALE
        fill_ns = request.submit_ns + 200
        fill_id = f"vfill:{request.client_order_id}:{now_ms}:{self._fill_seq}"
        rec = ObservedFillRecord(
            fill_id=fill_id,
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            fill_ns=fill_ns,
            fill_px=fill_px,
            fill_qty=request.qty,
            aggressor_side=request.side,
            liquidity_role=LiquidityRole.TAKER,
            fee_amount=fee_usdt,
            fee_asset="USDT",
            fee_usdt=fee_usdt,
            arrival_mid=ref_px,
            reference_px=ref_px,
            exchange_event_ns=fill_ns,
            receive_ns=fill_ns,
        )
        signed_delta = Decimal(request.side) * request.qty
        new_pos = self.positions.get(request.symbol, ZERO) + signed_delta
        if new_pos == ZERO:
            self.positions.pop(request.symbol, None)
        else:
            self.positions[request.symbol] = new_pos
        self.cash -= signed_delta * fill_px + fee_usdt
        self.total_fees_usdt += fee_usdt
        self.fills.append(rec)
        return VenueOrderResult(
            accepted=True,
            order_state=OrderState.ACKNOWLEDGED,
            fills=(rec,),
            exchange_event_ns=ev_ns,
        )

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool:
        del symbol, is_algo, now_ms
        self.open_orders.pop(client_order_id, None)
        return True

    @exact_decimal
    def check_stop_triggers(
        self,
        symbol_extrema: Mapping[str, Any],
        *,
        now_ms: int,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
    ) -> tuple[ObservedFillRecord, ...]:
        """Trigger and fill any active PROTECTIVE_STOP crossed by symbol bar [low, high] extrema."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        parsed = _parse_symbol_extrema(symbol_extrema)
        resolver = filter_resolver or resolve_effective_filter
        triggered: list[ObservedFillRecord] = []
        for cid in sorted(self.open_orders):
            order = self.open_orders.get(cid)
            if order is None:
                continue
            if (
                order.intent_kind != IntentKind.PROTECTIVE_STOP
                or order.order_state not in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL)
                or order.stop_px is None
                or order.remaining_qty <= ZERO
            ):
                continue
            extrema = parsed.get(order.symbol)
            if extrema is None:
                continue
            bar_low, bar_high = extrema
            stop_px = order.stop_px
            crossed = (order.side == -1 and bar_low <= stop_px) or (
                order.side == 1 and bar_high >= stop_px
            )
            if not crossed:
                continue
            cur_pos = self.positions.get(order.symbol, ZERO)
            if cur_pos == ZERO:
                self.open_orders.pop(cid, None)
                continue
            expected_side = -1 if cur_pos > ZERO else 1
            if order.side != expected_side:
                continue
            fill_qty = min(order.remaining_qty, abs(cur_pos))
            if fill_qty <= ZERO:
                continue

            if order.side == -1:
                base_px = min(stop_px, bar_high)
                fill_px = base_px * (ONE - self.impact_bps / BPS_SCALE)
            else:
                base_px = max(stop_px, bar_low)
                fill_px = base_px * (ONE + self.impact_bps / BPS_SCALE)
            eff = resolver(order.symbol, now_ms)
            taker_bps = eff.taker_fee_bps if eff is not None else Decimal("4.0")
            fee_usdt = fill_qty * fill_px * taker_bps / BPS_SCALE

            self._fill_seq += 1
            fill_ns = max(now_ms * NS_PER_MS, order.exchange_event_ns + 1) + self._fill_seq
            fill_id = f"slfill:{cid}:{now_ms}:{self._fill_seq}"
            rec = ObservedFillRecord(
                fill_id=fill_id,
                client_order_id=cid,
                symbol=order.symbol,
                side=order.side,
                fill_ns=fill_ns,
                fill_px=fill_px,
                fill_qty=fill_qty,
                aggressor_side=order.side,
                liquidity_role=LiquidityRole.TAKER,
                fee_amount=fee_usdt,
                fee_asset="USDT",
                fee_usdt=fee_usdt,
                arrival_mid=stop_px,
                reference_px=stop_px,
                exchange_event_ns=fill_ns,
                receive_ns=fill_ns,
            )
            signed_delta = Decimal(order.side) * fill_qty
            new_pos = cur_pos + signed_delta
            if new_pos == ZERO:
                self.positions.pop(order.symbol, None)
            else:
                self.positions[order.symbol] = new_pos
            self.cash -= signed_delta * fill_px + fee_usdt
            self.total_fees_usdt += fee_usdt
            self.fills.append(rec)
            new_rem = order.remaining_qty - fill_qty
            if new_rem <= ZERO:
                self.open_orders.pop(cid, None)
            else:
                self.open_orders[cid] = ObservedOrderSnapshot(
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    order_state=OrderState.PARTIAL,
                    original_qty=order.original_qty,
                    cumulative_filled_qty=order.cumulative_filled_qty + fill_qty,
                    remaining_qty=new_rem,
                    order_px=order.order_px,
                    reduce_only=order.reduce_only,
                    intent_kind=order.intent_kind,
                    exchange_event_ns=fill_ns,
                    order_type=order.order_type,
                    stop_px=order.stop_px,
                )
            triggered.append(rec)
        return tuple(triggered)

    @exact_decimal
    def apply_funding(self, record: ObservedFundingRecord) -> None:
        if any(f.settlement_id == record.settlement_id for f in self.funding_settlements):
            return
        self.cash += record.observed_funding
        self.total_funding_usdt += record.observed_funding
        self.funding_settlements.append(record)

    def query_account_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        return ObservedAccountSnapshot(
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.connection_epoch,
            cash=self.cash,
            total_fees_usdt=self.total_fees_usdt,
            positions={s: q for s, q in sorted(self.positions.items()) if q != ZERO},
            open_orders=tuple(
                self.open_orders[cid] for cid in sorted(self.open_orders)
            ),
            fills=tuple(self.fills),
            funding_settlements=tuple(self.funding_settlements),
        )

    def sync_from_engine(self, engine: ExecutionSafetyEngine) -> None:
        """Align independent venue view with a restored engine's committed state."""
        self.cash = engine.cash
        self.total_fees_usdt = engine.total_fees_usdt
        self.total_funding_usdt = engine.total_funding_usdt
        self.connection_epoch = max(self.connection_epoch, engine.connection_epoch)
        self.positions = {s: q for s, q in engine.positions.items() if q != ZERO}
        self.open_orders.clear()
        for cid, order in sorted(engine.orders.items()):
            if order.state in TERMINAL_ORDER_STATES:
                continue
            self.open_orders[cid] = ObservedOrderSnapshot(
                client_order_id=cid,
                symbol=order.symbol,
                side=order.side,
                order_state=order.state,
                original_qty=order.original_qty,
                cumulative_filled_qty=order.cumulative_filled_qty,
                remaining_qty=order.remaining_qty,
                order_px=order.order_px,
                reduce_only=order.reduce_only,
                intent_kind=order.intent_kind,
                exchange_event_ns=order.ack_ns or order.submit_ns or 0,
                order_type=order.order_type,
                stop_px=order.stop_px,
            )


@dataclass(frozen=True, slots=True)
class UnfillableSuppressedEvent:
    """Honest telemetry emitted whenever ROUND_FLOOR or min_notional*buffer suppresses an order."""

    symbol: str
    decision_ms: int
    reason: str
    action: str
    target_weight: Decimal
    equity_usdt: Decimal
    ref_px: Decimal
    raw_qty: Decimal
    floored_qty: Decimal
    raw_notional_usdt: Decimal
    floored_notional_usdt: Decimal
    min_qty: Decimal
    step_size: Decimal
    min_notional: Decimal
    min_notional_buffer: Decimal
    min_notional_floor_usdt: Decimal
    code: str = "UNFILLABLE_SUPPRESSED"
    residual_carried: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "symbol": self.symbol,
            "decision_ms": self.decision_ms,
            "reason": self.reason,
            "action": self.action,
            "target_weight": format_canonical_decimal(self.target_weight),
            "equity_usdt": format_canonical_decimal(self.equity_usdt),
            "ref_px": format_canonical_decimal(self.ref_px),
            "raw_qty": format_canonical_decimal(self.raw_qty),
            "floored_qty": format_canonical_decimal(self.floored_qty),
            "raw_notional_usdt": format_canonical_decimal(self.raw_notional_usdt),
            "floored_notional_usdt": format_canonical_decimal(self.floored_notional_usdt),
            "min_qty": format_canonical_decimal(self.min_qty),
            "step_size": format_canonical_decimal(self.step_size),
            "min_notional": format_canonical_decimal(self.min_notional),
            "min_notional_buffer": format_canonical_decimal(self.min_notional_buffer),
            "min_notional_floor_usdt": format_canonical_decimal(self.min_notional_floor_usdt),
            "residual_carried": self.residual_carried,
        }


@dataclass(frozen=True, slots=True)
class RebalanceOrderRecord:
    """Ordered audit entry for every ENTRY / EXIT / FLATTEN order executed in a cycle."""

    seq: int
    phase: str  # "REDUCE_ONLY_EXIT" | "ENTRY" | "FLATTEN"
    symbol: str
    side: int
    intent_kind: IntentKind
    reduce_only: bool
    client_order_id: str
    qty: Decimal
    ref_px: Decimal
    fill_px: Decimal | None
    fee_usdt: Decimal
    slippage_usdt: Decimal
    stop_px: Decimal | None
    order_state: OrderState

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "phase": self.phase,
            "symbol": self.symbol,
            "side": self.side,
            "intent_kind": self.intent_kind.value,
            "reduce_only": self.reduce_only,
            "client_order_id": self.client_order_id,
            "qty": format_canonical_decimal(self.qty),
            "ref_px": format_canonical_decimal(self.ref_px),
            "fill_px": format_canonical_decimal(self.fill_px),
            "fee_usdt": format_canonical_decimal(self.fee_usdt),
            "slippage_usdt": format_canonical_decimal(self.slippage_usdt),
            "stop_px": format_canonical_decimal(self.stop_px),
            "order_state": self.order_state.value,
        }


@dataclass(frozen=True, slots=True)
class ProtectiveStopAction:
    """Audit record for EXEC-05 atomic Algo-SL placement, replacement, retention, or cancel."""

    symbol: str
    action: str  # "PLACED" | "REPLACED" | "REPLACED_OLD_CANCEL_PENDING" | "CANCELED" | "CANCEL_PENDING" | "RETAINED" | "INITIAL_STOP_REJECTED" | "REPLACEMENT_REJECTED_OLD_INSUFFICIENT" | "REPLACEMENT_REJECTED_OLD_SUFFICIENT" | "EMERGENCY_REDUCED" | "HALTED_UNCOVERED_PROTECTION"
    new_client_order_id: str | None
    old_client_order_id: str | None
    stop_px: Decimal | None
    qty: Decimal
    uncovered_qty_after: Decimal
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "action": self.action,
            "new_client_order_id": self.new_client_order_id,
            "old_client_order_id": self.old_client_order_id,
            "stop_px": format_canonical_decimal(self.stop_px),
            "qty": format_canonical_decimal(self.qty),
            "uncovered_qty_after": format_canonical_decimal(self.uncovered_qty_after),
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class FlattenSymbolStatus:
    """Per-symbol honest outcome for PortfolioRebalancer.flatten_all."""

    symbol: str
    status: str  # "FLATTENED" | "PARTIAL_EXIT" | "FLATTEN_INCOMPLETE" | "FILTER_UNAVAILABLE_EXIT_BLOCKED" | "MARK_UNAVAILABLE_EXIT_BLOCKED"
    initial_qty: Decimal
    remaining_qty: Decimal
    open_exit_order_ids: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "initial_qty": format_canonical_decimal(self.initial_qty),
            "remaining_qty": format_canonical_decimal(self.remaining_qty),
            "open_exit_order_ids": list(self.open_exit_order_ids),
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class FlattenResult:
    """Honest structured result of PortfolioRebalancer.flatten_all (F5).

    Supports sequence/len iteration over ``flattened_symbols`` (ONLY symbols verified
    at ZERO position with zero open/pending exit orders) while exposing full status.
    """

    flattened_symbols: tuple[str, ...]
    all_flattened: bool
    outstanding_positions: Mapping[str, Decimal]
    symbol_statuses: Mapping[str, FlattenSymbolStatus]
    faults: tuple[dict[str, Any], ...]
    executed_orders: tuple[RebalanceOrderRecord, ...]
    protective_stop_actions: tuple[ProtectiveStopAction, ...]
    pending_cancel_stop_ids: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __len__(self) -> int:
        return len(self.flattened_symbols)

    def __iter__(self):
        return iter(self.flattened_symbols)

    def __bool__(self) -> bool:
        return bool(self.flattened_symbols)

    @property
    def partial_exits(self) -> dict[str, Decimal]:
        return {
            sym: st.remaining_qty
            for sym, st in self.symbol_statuses.items()
            if st.status in ("PARTIAL_EXIT", "FLATTEN_INCOMPLETE") and st.remaining_qty != ZERO
        }

    @property
    def blocked_symbols(self) -> dict[str, str]:
        return {
            sym: st.status
            for sym, st in self.symbol_statuses.items()
            if st.status in ("FILTER_UNAVAILABLE_EXIT_BLOCKED", "MARK_UNAVAILABLE_EXIT_BLOCKED")
        }

    @property
    def fault_codes(self) -> tuple[str, ...]:
        return tuple(str(f.get("code", "")) for f in self.faults if f.get("code"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "flattened_symbols": list(self.flattened_symbols),
            "all_flattened": self.all_flattened,
            "outstanding_positions": {
                s: format_canonical_decimal(q)
                for s, q in sorted(self.outstanding_positions.items())
            },
            "symbol_statuses": {
                s: st.to_dict() for s, st in sorted(self.symbol_statuses.items())
            },
            "faults": [dict(f) for f in self.faults],
            "executed_orders": [o.to_dict() for o in self.executed_orders],
            "protective_stop_actions": [a.to_dict() for a in self.protective_stop_actions],
            "pending_cancel_stop_ids": {
                s: list(cids) for s, cids in sorted(self.pending_cancel_stop_ids.items())
            },
        }


@dataclass(frozen=True, slots=True)
class RebalanceCycleResult:
    """Complete deterministic output of one PortfolioRebalancer cycle."""

    strategy_id: str
    strategy_version: str
    spec_sha256: str
    decision_ms: int
    decision_sha256: str
    equity_before_usdt: Decimal
    equity_after_usdt: Decimal
    fees_usdt: Decimal
    slippage_usdt: Decimal
    funding_usdt: Decimal
    turnover_usdt: Decimal
    executed_orders: tuple[RebalanceOrderRecord, ...]
    protective_stop_actions: tuple[ProtectiveStopAction, ...]
    suppressed: tuple[UnfillableSuppressedEvent, ...]
    deadband_held: tuple[str, ...]
    positions_after: Mapping[str, Decimal]
    realized_weights_after: Mapping[str, Decimal]
    gross_leverage_after: Decimal
    max_leg_leverage_after: Decimal
    uncovered_protection_qty: Decimal
    state_sha256: str | None
    account_state: AccountState
    pending_cancel_stop_ids: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    faults: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "decision_ms": self.decision_ms,
            "decision_sha256": self.decision_sha256,
            "equity_before_usdt": format_canonical_decimal(self.equity_before_usdt),
            "equity_after_usdt": format_canonical_decimal(self.equity_after_usdt),
            "fees_usdt": format_canonical_decimal(self.fees_usdt),
            "slippage_usdt": format_canonical_decimal(self.slippage_usdt),
            "funding_usdt": format_canonical_decimal(self.funding_usdt),
            "turnover_usdt": format_canonical_decimal(self.turnover_usdt),
            "executed_orders": [o.to_dict() for o in self.executed_orders],
            "protective_stop_actions": [a.to_dict() for a in self.protective_stop_actions],
            "suppressed": [s.to_dict() for s in self.suppressed],
            "deadband_held": list(self.deadband_held),
            "positions_after": {
                s: format_canonical_decimal(q) for s, q in sorted(self.positions_after.items())
            },
            "realized_weights_after": {
                s: format_canonical_decimal(w)
                for s, w in sorted(self.realized_weights_after.items())
            },
            "gross_leverage_after": format_canonical_decimal(self.gross_leverage_after),
            "max_leg_leverage_after": format_canonical_decimal(self.max_leg_leverage_after),
            "uncovered_protection_qty": format_canonical_decimal(self.uncovered_protection_qty),
            "state_sha256": self.state_sha256,
            "account_state": self.account_state.value,
            "pending_cancel_stop_ids": {
                s: list(cids) for s, cids in sorted(self.pending_cancel_stop_ids.items())
            },
            "faults": [dict(f) for f in self.faults],
        }


@dataclass
class _DailyStats:
    """Mutable per-UTC-day accounting summary persisted in rebalancer checkpoint."""

    utc_day: int
    start_equity_usdt: Decimal
    end_equity_usdt: Decimal
    fees_usdt: Decimal = ZERO
    slippage_usdt: Decimal = ZERO
    funding_usdt: Decimal = ZERO
    turnover_usdt: Decimal = ZERO
    orders_executed: int = 0
    restart_count: int = 0
    cycles: dict[str, str] = field(default_factory=dict)  # str(decision_ms) -> decision_sha256
    suppressed_by_symbol: dict[str, int] = field(default_factory=dict)
    suppressed_notional_by_symbol_usdt: dict[str, Decimal] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "utc_day": self.utc_day,
            "start_equity_usdt": format_canonical_decimal(self.start_equity_usdt),
            "end_equity_usdt": format_canonical_decimal(self.end_equity_usdt),
            "fees_usdt": format_canonical_decimal(self.fees_usdt),
            "slippage_usdt": format_canonical_decimal(self.slippage_usdt),
            "funding_usdt": format_canonical_decimal(self.funding_usdt),
            "turnover_usdt": format_canonical_decimal(self.turnover_usdt),
            "orders_executed": self.orders_executed,
            "restart_count": self.restart_count,
            "cycles": dict(sorted(self.cycles.items())),
            "suppressed_by_symbol": dict(sorted(self.suppressed_by_symbol.items())),
            "suppressed_notional_by_symbol_usdt": {
                k: format_canonical_decimal(v)
                for k, v in sorted(self.suppressed_notional_by_symbol_usdt.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _DailyStats:
        return cls(
            utc_day=int(data["utc_day"]),
            start_equity_usdt=parse_decimal(data["start_equity_usdt"], name="start_equity_usdt"),
            end_equity_usdt=parse_decimal(data["end_equity_usdt"], name="end_equity_usdt"),
            fees_usdt=parse_decimal(data.get("fees_usdt", "0"), name="fees_usdt"),
            slippage_usdt=parse_decimal(data.get("slippage_usdt", "0"), name="slippage_usdt"),
            funding_usdt=parse_decimal(data.get("funding_usdt", "0"), name="funding_usdt"),
            turnover_usdt=parse_decimal(data.get("turnover_usdt", "0"), name="turnover_usdt"),
            orders_executed=int(data.get("orders_executed", 0)),
            restart_count=int(data.get("restart_count", 0)),
            cycles={str(k): str(v) for k, v in (data.get("cycles") or {}).items()},
            suppressed_by_symbol={
                str(k): int(v) for k, v in (data.get("suppressed_by_symbol") or {}).items()
            },
            suppressed_notional_by_symbol_usdt={
                str(k): parse_decimal(v, name=f"suppressed_notional[{k}]")
                for k, v in (data.get("suppressed_notional_by_symbol_usdt") or {}).items()
            },
        )


def build_portfolio_safety_config(
    manifest: CandidateManifestV2,
    *,
    run_id: str,
    sink: ExecutionSinkKind = ExecutionSinkKind.SYNTHETIC_LIVE,
    initial_cash: Decimal = Decimal("500"),
    config_hash: str | None = None,
    daily_loss_limit_fraction: Decimal = Decimal("0.05"),
) -> SafetyEngineConfig:
    """Build a SafetyEngineConfig aligned with ABI-V4 portfolio leverage and catastrophe stops."""
    max_gross = min(manifest.execution_profile.max_gross_leverage, DEFAULT_MAX_GROSS_LEVERAGE)
    require_contract(max_gross <= DEFAULT_MAX_GROSS_LEVERAGE, "GROSS_LEVERAGE_CAP_BREACH")
    return SafetyEngineConfig(
        run_id=run_id,
        sink=sink,
        initial_cash=parse_decimal(initial_cash, name="initial_cash"),
        strategy_hash=manifest.spec_sha256,
        config_hash=config_hash or manifest.artifact_sha256[:16],
        daily_loss_limit_fraction=daily_loss_limit_fraction,
        max_gross_leverage=max_gross,
        # Catastrophe stop distance is 15%..35%, so at 1.85x gross leverage worst-case stop
        # exposure is ~0.65x NAV. Portfolio leverage caps (<=1.85 gross, <=0.95 leg) are enforced
        # with zero tolerance directly by PortfolioRebalancer and ExecutionSafetyEngine.
        sleeve_a_gross_cap_fraction=Decimal("1.0"),
        combined_ab_gross_cap_fraction=Decimal("1.0"),
        max_lot_distortion=Decimal("1.0"),
    )


def _extract_marks_from_frame(
    frame: CrossAssetFrameV2,
    symbols: Sequence[str],
    explicit_marks: Mapping[str, Decimal | str | int] | None,
) -> dict[str, Decimal]:
    marks: dict[str, Decimal] = {}
    if explicit_marks is not None:
        for sym, px in explicit_marks.items():
            parsed = parse_strict_decimal(px, f"marks[{sym}]", positive=True)
            assert parsed is not None
            marks[sym] = parsed
    for sym in symbols:
        if sym in marks:
            continue
        sym_bars = frame.bars.get(sym, {})
        chosen = None
        for tf in ("5m", "1h", "15m", "4h", "1d"):
            seq = sym_bars.get(tf)
            if seq:
                chosen = seq[-1]
                break
        require_contract(chosen is not None, "MISSING_SYMBOL_MARK_PRICE", sym)
        raw_close = chosen["close"] if isinstance(chosen, Mapping) else chosen.close
        parsed = parse_strict_decimal(raw_close, f"bar.close[{sym}]", positive=True)
        assert parsed is not None
        marks[sym] = parsed
    return marks


@exact_decimal
def _estimate_atr_24h_from_frame(
    frame: CrossAssetFrameV2,
    symbols: Sequence[str],
    explicit_atr: Mapping[str, Decimal | str | int] | None,
) -> dict[str, Decimal | None]:
    out: dict[str, Decimal | None] = {}
    if explicit_atr is not None:
        for sym, val in explicit_atr.items():
            out[sym] = parse_strict_decimal(val, f"atr_24h[{sym}]", allow_none=True, nonnegative=True)
    for sym in symbols:
        if sym in out:
            continue
        hourly = frame.bars.get(sym, {}).get("1h", ())
        if len(hourly) < 2:
            out[sym] = None
            continue
        window = hourly[-25:]
        trs: list[Decimal] = []
        for idx in range(1, len(window)):
            prev_b = window[idx - 1]
            cur_b = window[idx]
            prev_c = parse_strict_decimal(
                prev_b["close"] if isinstance(prev_b, Mapping) else prev_b.close,
                "prev_close",
                positive=True,
            )
            hi = parse_strict_decimal(
                cur_b["high"] if isinstance(cur_b, Mapping) else cur_b.high, "high", positive=True
            )
            lo = parse_strict_decimal(
                cur_b["low"] if isinstance(cur_b, Mapping) else cur_b.low, "low", positive=True
            )
            assert prev_c is not None and hi is not None and lo is not None
            trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
        out[sym] = (sum(trs, ZERO) / Decimal(len(trs))) if trs else None
    return out


def _parse_symbol_extrema(
    symbol_extrema: Mapping[str, Any],
) -> dict[str, tuple[Decimal, Decimal]]:
    """Parse per-symbol bar [low, high] extrema from tuples, dicts, or single prices."""
    out: dict[str, tuple[Decimal, Decimal]] = {}
    for sym, raw in symbol_extrema.items():
        if isinstance(raw, Mapping):
            lows: list[Decimal] = []
            highs: list[Decimal] = []
            for key in ("low", "perp_low", "mark_low"):
                if raw.get(key) is not None:
                    v = parse_strict_decimal(raw[key], f"extrema[{sym}].{key}", positive=True)
                    assert v is not None
                    lows.append(v)
            for key in ("high", "perp_high", "mark_high"):
                if raw.get(key) is not None:
                    v = parse_strict_decimal(raw[key], f"extrema[{sym}].{key}", positive=True)
                    assert v is not None
                    highs.append(v)
            require_contract(bool(lows) and bool(highs), "INVALID_STOP_EXTREMA", str(sym))
            lo, hi = min(lows), max(highs)
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 2:
            lo = parse_strict_decimal(raw[0], f"extrema[{sym}][0]", positive=True)
            hi = parse_strict_decimal(raw[1], f"extrema[{sym}][1]", positive=True)
            assert lo is not None and hi is not None
        else:
            px = parse_strict_decimal(raw, f"extrema[{sym}]", positive=True)
            assert px is not None
            lo, hi = px, px
        require_contract(lo <= hi, "INVALID_STOP_EXTREMA_ORDER", str(sym))
        out[str(sym)] = (lo, hi)
    return out


def _validate_funding_records(
    funding: Sequence[tuple[int, str, Decimal, Decimal]],
    decision_ms: int,
) -> list[tuple[int, str, Decimal, Decimal]]:
    """Validate causal funding settlement records fail-closed before any state mutation (F6)."""
    validated_funding: list[tuple[int, str, Decimal, Decimal]] = []
    for entry in funding:
        require_contract(len(entry) == 4, "INVALID_FUNDING_RECORD")
        f_ms_raw, f_sym, f_rate, f_mark = entry
        if type(f_ms_raw) is not int or f_ms_raw < 0 or f_ms_raw > decision_ms:
            raise StrategyContractError(
                "FUTURE_FUNDING_SETTLEMENT",
                f"symbol={f_sym} funding_ms={f_ms_raw} decision_ms={decision_ms}",
            )
        f_rate_d = parse_strict_decimal(f_rate, "funding_rate")
        f_mark_d = parse_strict_decimal(f_mark, "funding_mark", positive=True)
        assert f_rate_d is not None and f_mark_d is not None
        validated_funding.append((f_ms_raw, str(f_sym), f_rate_d, f_mark_d))
    validated_funding.sort(key=lambda item: (item[0], item[1]))
    return validated_funding


class PortfolioRebalancer:
    """Strategy-agnostic ABI-V4 rebalancer over the frozen Gate J1 ExecutionSafetyEngine."""

    def __init__(
        self,
        loaded: LoadedPortfolioPlugin | PortfolioPluginV2,
        *,
        engine: ExecutionSafetyEngine | None = None,
        venue: RebalanceVenueAdapter | None = None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        execution_profile: ExecutionProfileSpecV2 | None = None,
        initial_cash: Decimal = Decimal("500"),
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
        sink: ExecutionSinkKind = ExecutionSinkKind.SYNTHETIC_LIVE,
        start_ms: int | None = None,
        run_id: str | None = None,
        ledger_jsonl_path: Path | None = None,
    ) -> None:
        if isinstance(loaded, LoadedPortfolioPlugin):
            self.manifest: CandidateManifestV2 = loaded.manifest
            self.plugin: PortfolioPluginV2 = loaded.plugin
            self.artifact_path: Path | None = loaded.artifact_path
            self.manifest_path: Path | None = loaded.manifest_path
        else:
            require_contract(isinstance(loaded, PortfolioPluginV2), "INVALID_PORTFOLIO_PLUGIN_V2")
            self.manifest = loaded.manifest_v2
            self.plugin = loaded
            self.artifact_path = None
            self.manifest_path = None

        self._explicit_execution_profile: ExecutionProfileSpecV2 | None = execution_profile
        self.profile: ExecutionProfileSpecV2 = execution_profile or self.manifest.execution_profile
        require_contract(
            self.profile.max_gross_leverage <= DEFAULT_MAX_GROSS_LEVERAGE,
            "GROSS_LEVERAGE_CAP_BREACH",
            str(self.profile.max_gross_leverage),
        )
        require_contract(
            self.profile.max_leg_leverage <= DEFAULT_MAX_LEG_LEVERAGE,
            "LEG_LEVERAGE_CAP_BREACH",
            str(self.profile.max_leg_leverage),
        )
        require_contract(self.profile.rounding_mode == "ROUND_FLOOR", "ROUND_FLOOR_REQUIRED")

        self.filter_resolver = filter_resolver or resolve_effective_filter
        self.impact_bps = parse_decimal(impact_bps, name="impact_bps")
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")

        if engine is None:
            cfg = build_portfolio_safety_config(
                self.manifest,
                run_id=run_id or f"v4-{self.manifest.strategy_id}-{self.manifest.spec_sha256[:8]}",
                sink=sink,
                initial_cash=self.initial_cash,
            )
            ledger = (
                ExecutionEventLedger(jsonl_path=Path(ledger_jsonl_path))
                if ledger_jsonl_path is not None
                else None
            )
            engine = ExecutionSafetyEngine(cfg, ledger=ledger)
            if start_ms is not None:
                engine.bootstrap_and_reconcile(checkpoint_ns=start_ms * NS_PER_MS)
        self.engine: ExecutionSafetyEngine = engine
        self._owns_venue: bool = venue is None
        self.venue: RebalanceVenueAdapter = (
            venue
            if venue is not None
            else SimulatedTakerVenue(
                initial_cash=self.engine.config.initial_cash,
                impact_bps=self.impact_bps,
            )
        )

        # Restart-safe state (symbol="PORTFOLIO") and monotonic counters.
        self.state: StrategyStateV2 | None = None
        self.last_decision_ms: int | None = None
        self.child_seq: int = 0
        self.cycle_count: int = 0
        self.latest_decision: dict[str, Any] | None = None
        self.latest_marks: dict[str, Decimal] = {}
        self.suppressed_counts: dict[str, int] = {}
        self.recent_suppressed: list[dict[str, Any]] = []
        self.daily_stats: dict[int, _DailyStats] = {}
        self._active_stop_px: dict[str, Decimal] = {}
        self._avg_entry_px: dict[str, Decimal] = {}
        self.pending_cancel_stop_ids: dict[str, list[str]] = {}
        self._reconcile_avg_entry_px_from_engine()

    def _pending_cancel_snapshot(self) -> Mapping[str, tuple[str, ...]]:
        return MappingProxyType(
            {s: tuple(cids) for s, cids in sorted(self.pending_cancel_stop_ids.items()) if cids}
        )

    def _record_pending_cancel_stop(self, symbol: str, cid: str) -> None:
        cids = self.pending_cancel_stop_ids.setdefault(symbol, [])
        if cid not in cids:
            cids.append(cid)

    def _clear_pending_cancel_stop(self, symbol: str, cid: str) -> None:
        cids = self.pending_cancel_stop_ids.get(symbol)
        if not cids:
            return
        if cid in cids:
            cids.remove(cid)
        if not cids:
            self.pending_cancel_stop_ids.pop(symbol, None)

    @exact_decimal
    def _update_avg_entry_px(
        self,
        *,
        symbol: str,
        prev_pos: Decimal,
        fill_side: int,
        fill_qty: Decimal,
        fill_px: Decimal,
    ) -> None:
        """Maintain exact per-symbol weighted-average entry price across opens, adds, reduces, flips."""
        signed_delta = Decimal(fill_side) * fill_qty
        new_pos = prev_pos + signed_delta
        if new_pos == ZERO:
            self._avg_entry_px.pop(symbol, None)
            return
        if prev_pos == ZERO or (prev_pos > ZERO) != (new_pos > ZERO):
            self._avg_entry_px[symbol] = fill_px
            return
        if abs(new_pos) > abs(prev_pos):
            base_avg = self._avg_entry_px.get(symbol)
            if base_avg is None or base_avg <= ZERO:
                base_avg = fill_px
            self._avg_entry_px[symbol] = (abs(prev_pos) * base_avg + fill_qty * fill_px) / abs(new_pos)
            return
        # Same-direction reduce preserves weighted-average entry price.
        if symbol not in self._avg_entry_px or self._avg_entry_px[symbol] <= ZERO:
            self._avg_entry_px[symbol] = fill_px

    @exact_decimal
    def _reconcile_avg_entry_px_from_engine(self) -> None:
        """Reconcile per-symbol weighted-average entry price from engine fill ledger & open positions."""
        reconstructed_pos: dict[str, Decimal] = {}
        reconstructed_avg: dict[str, Decimal] = {}
        for ev in self.engine.ledger.fill_events:
            ord_obj = self.engine.orders.get(ev.client_order_id)
            if ord_obj is None:
                continue
            sym = ord_obj.symbol
            prev_pos = reconstructed_pos.get(sym, ZERO)
            signed_delta = Decimal(ord_obj.side) * ev.fill_qty
            new_pos = prev_pos + signed_delta
            reconstructed_pos[sym] = new_pos
            if new_pos == ZERO:
                reconstructed_avg.pop(sym, None)
            elif prev_pos == ZERO or (prev_pos > ZERO) != (new_pos > ZERO):
                reconstructed_avg[sym] = ev.fill_px
            elif abs(new_pos) > abs(prev_pos):
                base = reconstructed_avg.get(sym, ev.fill_px)
                reconstructed_avg[sym] = (abs(prev_pos) * base + ev.fill_qty * ev.fill_px) / abs(
                    new_pos
                )
        for sym in list(self._avg_entry_px.keys()):
            if self.engine.positions.get(sym, ZERO) == ZERO:
                self._avg_entry_px.pop(sym, None)
        for sym, pos in self.engine.positions.items():
            if pos == ZERO:
                continue
            if sym not in self._avg_entry_px or self._avg_entry_px[sym] <= ZERO:
                if sym in reconstructed_avg and reconstructed_avg[sym] > ZERO:
                    self._avg_entry_px[sym] = reconstructed_avg[sym]
                else:
                    fallback = self.latest_marks.get(sym) or self.engine.last_marks.get(sym)
                    if fallback is not None and fallback > ZERO:
                        self._avg_entry_px[sym] = fallback

    def _retry_pending_cancel_stops(
        self,
        *,
        now_ms: int,
        stop_actions: list[ProtectiveStopAction],
    ) -> None:
        """Retry canceling any previously refused/pending-cancel old protective stops (F4)."""
        for sym in sorted(self.pending_cancel_stop_ids):
            for cid in list(self.pending_cancel_stop_ids.get(sym, ())):
                ord_obj = self.engine.orders.get(cid)
                if ord_obj is None or ord_obj.state in TERMINAL_ORDER_STATES:
                    self._clear_pending_cancel_stop(sym, cid)
                    continue
                canceled = self._cancel_order_clean(cid, now_ms=now_ms)
                if canceled:
                    self._clear_pending_cancel_stop(sym, cid)
                    stop_actions.append(
                        ProtectiveStopAction(
                            symbol=sym,
                            action="CANCELED",
                            new_client_order_id=None,
                            old_client_order_id=cid,
                            stop_px=None,
                            qty=ZERO,
                            uncovered_qty_after=self.engine.uncovered_protection_qty(sym),
                            detail="PENDING_CANCEL_RECONCILED",
                        )
                    )

    def _open_exit_order_ids(self, symbol: str) -> tuple[str, ...]:
        return tuple(
            cid
            for cid, o in sorted(self.engine.orders.items())
            if o.symbol == symbol
            and o.intent_kind in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
            and o.state not in TERMINAL_ORDER_STATES
        )

    @exact_decimal
    def _liquidation_cap_stop(
        self,
        *,
        side: int,
        avg_entry_px: Decimal,
        leverage: Decimal,
        eff: EffectiveFilterSpec,
    ) -> Decimal:
        """Compute weighted-average-entry liquidation safety stop bound."""
        spec = self.manifest.catastrophe_stop
        eff_lev = max(ONE, leverage)
        cap_dist = min(spec.max_distance_pct, (ONE / eff_lev) * spec.liquidation_safety_fraction)
        raw_cap = avg_entry_px * (ONE - cap_dist) if side == 1 else avg_entry_px * (ONE + cap_dist)
        return quantize_stop_adverse(raw_cap, eff.tick_size, side=side)

    def _stop_violates_liquidation_cap(
        self,
        *,
        side: int,
        stop_px: Decimal,
        avg_entry_px: Decimal,
        leverage: Decimal,
        eff: EffectiveFilterSpec,
    ) -> tuple[bool, Decimal]:
        cap_stop = self._liquidation_cap_stop(
            side=side,
            avg_entry_px=avg_entry_px,
            leverage=leverage,
            eff=eff,
        )
        violates = (stop_px < cap_stop) if side == 1 else (stop_px > cap_stop)
        return violates, cap_stop

    @exact_decimal
    def check_stop_triggers(
        self,
        symbol_extrema: Mapping[str, Any],
        *,
        now_ms: int,
    ) -> tuple[ObservedFillRecord, ...]:
        """Process protective stop trigger fills when bar extrema cross an active stop (F1)."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        trigger_fn = getattr(self.venue, "check_stop_triggers", None)
        if not callable(trigger_fn):
            return ()
        triggered: tuple[ObservedFillRecord, ...] = tuple(
            trigger_fn(symbol_extrema, now_ms=now_ms, filter_resolver=self.filter_resolver)
        )
        if not triggered:
            return ()
        utc_day = now_ms // DAY_MS
        daily = self.daily_stats.get(utc_day)
        for fill in triggered:
            prev_pos = self.engine.positions.get(fill.symbol, ZERO)
            recv_ns = self._ns(now_ms)
            self.engine.on_fill(fill, receive_ns=recv_ns, processing_ns=recv_ns)
            self._update_avg_entry_px(
                symbol=fill.symbol,
                prev_pos=prev_pos,
                fill_side=fill.side,
                fill_qty=fill.fill_qty,
                fill_px=fill.fill_px,
            )
            if self.engine.positions.get(fill.symbol, ZERO) == ZERO:
                self._active_stop_px.pop(fill.symbol, None)
                self._avg_entry_px.pop(fill.symbol, None)
                for cid in list(self.engine.active_protection_by_symbol.get(fill.symbol, ())):
                    ord_obj = self.engine.orders.get(cid)
                    if ord_obj is not None and ord_obj.state not in TERMINAL_ORDER_STATES:
                        if not self._cancel_order_clean(cid, now_ms=now_ms):
                            self._record_pending_cancel_stop(fill.symbol, cid)
                        else:
                            self._clear_pending_cancel_stop(fill.symbol, cid)
            if daily is not None:
                daily.fees_usdt += fill.fee_usdt
                daily.turnover_usdt += fill.fill_qty * fill.fill_px
                daily.orders_executed += 1
        return triggered

    def _next_seq(self) -> int:
        self.child_seq += 1
        return self.child_seq

    def _ns(self, ts_ms: int) -> int:
        return max(ts_ms * NS_PER_MS, self.engine._last_processing_ns + 1_000)

    def _record_suppressed(
        self,
        event: UnfillableSuppressedEvent,
        daily: _DailyStats,
        out_list: list[UnfillableSuppressedEvent],
    ) -> None:
        out_list.append(event)
        self.suppressed_counts[event.symbol] = self.suppressed_counts.get(event.symbol, 0) + 1
        daily.suppressed_by_symbol[event.symbol] = (
            daily.suppressed_by_symbol.get(event.symbol, 0) + 1
        )
        daily.suppressed_notional_by_symbol_usdt[event.symbol] = (
            daily.suppressed_notional_by_symbol_usdt.get(event.symbol, ZERO)
            + event.raw_notional_usdt
        )
        self.recent_suppressed.append(event.to_dict())
        if len(self.recent_suppressed) > _MAX_RECENT_SUPPRESSED:
            del self.recent_suppressed[:-_MAX_RECENT_SUPPRESSED]

    def _active_stop_order_id(self, symbol: str) -> str | None:
        active = self.engine.active_protection_by_symbol.get(symbol, [])
        for cid in reversed(active):
            ord_obj = self.engine.orders.get(cid)
            if ord_obj is not None and ord_obj.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL):
                return cid
        return None

    @exact_decimal
    def _compute_target_stop(
        self,
        *,
        symbol: str,
        side: int,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        atr_24h: Decimal | None,
        leverage: Decimal,
        decision_stop: Decimal | None,
        existing_stop: Decimal | None,
        projected_avg_entry_px: Decimal | None = None,
    ) -> Decimal:
        """Compute non-ratcheting, P0-02 non-loosening, tick-quantized emergency stop (F1).

        (a) Fresh open from flat or after flip: anchor to CatastropheStopSpecV2 at entry ref_px
            (optionally tightened by a valid decision_stop on fresh open only).
        (b) Same-direction open position (resize or hold): preserve existing confirmed stop
            without ratcheting on favorable price moves; tighten strictly to weighted-average-entry
            liquidation safety cap ONLY if existing stop violates that cap.
        """
        cur_pos = self.engine.positions.get(symbol, ZERO)
        same_dir_open = cur_pos != ZERO and (
            (cur_pos > ZERO and side == 1) or (cur_pos < ZERO and side == -1)
        )

        if same_dir_open:
            anchors: list[Decimal] = []
            if existing_stop is not None and existing_stop > ZERO:
                anchors.append(existing_stop)
            eng_auth = self.engine.position_stop_px.get(symbol)
            if eng_auth is not None and eng_auth > ZERO:
                anchors.append(eng_auth)
            tracked = self._active_stop_px.get(symbol)
            if tracked is not None and tracked > ZERO:
                anchors.append(tracked)
            if anchors:
                anchor_stop = max(anchors) if side == 1 else min(anchors)
                avg_entry = projected_avg_entry_px or self._avg_entry_px.get(symbol) or ref_px
                violates, cap_stop = self._stop_violates_liquidation_cap(
                    side=side,
                    stop_px=anchor_stop,
                    avg_entry_px=avg_entry,
                    leverage=max(ONE, leverage),
                    eff=eff,
                )
                if violates:
                    return max(anchor_stop, cap_stop) if side == 1 else min(anchor_stop, cap_stop)
                return anchor_stop

        raw_spec_stop = self.manifest.catastrophe_stop.compute_stop_price(
            side=side,
            reference_px=ref_px,
            atr_24h=atr_24h,
            leverage=max(ONE, leverage),
        )
        candidate = quantize_stop_adverse(raw_spec_stop, eff.tick_size, side=side)
        if decision_stop is not None:
            q_dec = quantize_stop_adverse(decision_stop, eff.tick_size, side=side)
            if (ref_px - q_dec) * side > ZERO:
                candidate = max(candidate, q_dec) if side == 1 else min(candidate, q_dec)

        if same_dir_open:
            eng_auth = self.engine.position_stop_px.get(symbol)
            if eng_auth is not None and eng_auth > ZERO:
                candidate = max(candidate, eng_auth) if side == 1 else min(candidate, eng_auth)
        return candidate

    def _cancel_order_clean(self, cid: str, *, now_ms: int) -> bool:
        order = self.engine.orders.get(cid)
        if order is None or order.state in TERMINAL_ORDER_STATES:
            return True
        req_ns = self._ns(now_ms)
        self.engine.request_cancel(cid, cancel_request_ns=req_ns)
        canceled = self.venue.cancel_order(
            cid,
            symbol=order.symbol,
            is_algo=(order.intent_kind == IntentKind.PROTECTIVE_STOP),
            now_ms=now_ms,
        )
        if canceled:
            ack_ns = self._ns(now_ms)
            self.engine.on_cancel_ack(cid, cancel_ack_ns=ack_ns, exchange_event_ns=ack_ns)
            return True
        return False

    def _submit_protective_stop_attempt(
        self,
        *,
        symbol: str,
        exit_side: int,
        abs_pos: Decimal,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        effective_stop: Decimal,
        old_cid: str | None,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        parent_intent_id: str | None,
    ) -> tuple[bool, bool, str | None, str]:
        """Single protective stop admit+submit attempt. Returns (confirmed, retryable, cid, detail)."""
        seq = self._next_seq()
        now_ns = self._ns(now_ms)
        sl_signal = SignalIntent(
            strategy_hash=self.manifest.spec_sha256,
            signal_id=f"{signal_tag}:{symbol}:sl:{seq}",
            symbol=symbol,
            side=exit_side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mark=marks.get(symbol, ref_px),
            decision_mid=ref_px,
            requested_risk_usdt=ZERO,
            target_qty=abs_pos,
            stop_px=effective_stop,
            exit_policy_id="CATASTROPHE_ALGO_SL_V4",
            sizing_policy_hash=self.manifest.spec_sha256,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            parent_intent_id=parent_intent_id,
            ttl_ms=None,
        )
        adm = self.engine.admit_and_reserve_order(
            signal=sl_signal,
            filter_spec=eff,
            now_ns=now_ns,
            child_seq=seq,
            replaces_order_id=old_cid,
            marks=marks,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
            return False, False, None, adm.detail

        new_cid = adm.client_order_id
        self.engine.mark_submitted(new_cid, submit_ns=self._ns(now_ms))
        res = self.venue.submit_order(
            adm.order_request,
            ref_px=ref_px,
            filter_spec=eff,
            now_ms=now_ms,
        )
        if not res.accepted or res.order_state == OrderState.REJECTED:
            self.engine.on_order_reject(
                new_cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "STOP_REJECTED",
            )
            return False, True, new_cid, res.reject_reason or "STOP_REJECTED"

        if res.order_state == OrderState.SUBMIT_UNKNOWN:
            self.engine.on_submit_unknown(
                new_cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "STOP_SUBMIT_UNKNOWN",
            )
            return False, False, new_cid, res.reject_reason or "STOP_SUBMIT_UNKNOWN"

        ack_ns = self._ns(now_ms)
        self.engine.on_order_ack(
            new_cid,
            ack_ns=ack_ns,
            exchange_event_ns=res.exchange_event_ns or ack_ns,
        )
        self._active_stop_px[symbol] = effective_stop
        return True, False, new_cid, "CONFIRMED_ATOMIC_SL"

    def _sync_protective_stop(
        self,
        *,
        symbol: str,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        stop_px: Decimal,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        stop_actions: list[ProtectiveStopAction],
        parent_intent_id: str | None = None,
        executed_orders: list[RebalanceOrderRecord] | None = None,
        faults: list[dict[str, Any]] | None = None,
        allow_recovery: bool = True,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Enforce EXEC-05 atomic protective stop placement/replacement + F4 bounded recovery."""
        pos = self.engine.positions.get(symbol, ZERO)
        old_cid = self._active_stop_order_id(symbol)
        if pos == ZERO:
            if old_cid is not None:
                canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                self._active_stop_px.pop(symbol, None)
                if canceled:
                    self._clear_pending_cancel_stop(symbol, old_cid)
                else:
                    self._record_pending_cancel_stop(symbol, old_cid)
                stop_actions.append(
                    ProtectiveStopAction(
                        symbol=symbol,
                        action="CANCELED" if canceled else "CANCEL_PENDING",
                        new_client_order_id=None,
                        old_client_order_id=old_cid,
                        stop_px=None,
                        qty=ZERO,
                        uncovered_qty_after=ZERO,
                        detail="POSITION_FLAT" if canceled else "POSITION_FLAT_CANCEL_UNCONFIRMED",
                    )
                )
            else:
                self._active_stop_px.pop(symbol, None)
            return ZERO, ZERO, ZERO

        abs_pos = abs(pos)
        exit_side = -1 if pos > ZERO else 1
        old_ord = self.engine.orders.get(old_cid) if old_cid is not None else None

        # Non-loosening verification against old active stop.
        effective_stop = stop_px
        if old_ord is not None and old_ord.stop_px is not None and (
            (pos > ZERO and effective_stop < old_ord.stop_px)
            or (pos < ZERO and effective_stop > old_ord.stop_px)
        ):
            effective_stop = old_ord.stop_px

        # If existing confirmed stop already matches exact qty and stop_px (no loosening/resize), retain it.
        if (
            old_ord is not None
            and old_ord.remaining_qty == abs_pos
            and old_ord.stop_px == effective_stop
            and self.engine.uncovered_protection_qty(symbol) == ZERO
        ):
            self._active_stop_px[symbol] = effective_stop
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action="RETAINED",
                    new_client_order_id=None,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=ZERO,
                    detail="EXISTING_STOP_CURRENT",
                )
            )
            return ZERO, ZERO, ZERO

        def _classify_reject_action(uncovered_now: Decimal) -> str:
            if old_cid is None:
                return "INITIAL_STOP_REJECTED"
            if uncovered_now > ZERO:
                return "REPLACEMENT_REJECTED_OLD_INSUFFICIENT"
            return "REPLACEMENT_REJECTED_OLD_SUFFICIENT"

        def _finalize_confirmed(new_cid: str) -> None:
            if old_cid is not None:
                canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                if canceled:
                    self._clear_pending_cancel_stop(symbol, old_cid)
                    action_name = "REPLACED"
                    detail_msg = "CONFIRMED_ATOMIC_SL"
                else:
                    self._record_pending_cancel_stop(symbol, old_cid)
                    action_name = "REPLACED_OLD_CANCEL_PENDING"
                    detail_msg = "OLD_STOP_CANCEL_REFUSED_DUAL_STOP_PENDING"
                    if faults is not None:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "OLD_STOP_CANCEL_PENDING",
                                "symbol": symbol,
                                "new_client_order_id": new_cid,
                                "old_client_order_id": old_cid,
                                "detail": detail_msg,
                            }
                        )
            else:
                action_name = "PLACED"
                detail_msg = "CONFIRMED_ATOMIC_SL"
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action=action_name,
                    new_client_order_id=new_cid,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=self.engine.uncovered_protection_qty(symbol),
                    detail=detail_msg,
                )
            )

        # Place new confirmed protective stop BEFORE canceling old active stop (EXEC-05 no-naked-gap).
        confirmed, retryable, new_cid, detail = self._submit_protective_stop_attempt(
            symbol=symbol,
            exit_side=exit_side,
            abs_pos=abs_pos,
            ref_px=ref_px,
            eff=eff,
            effective_stop=effective_stop,
            old_cid=old_cid,
            marks=marks,
            now_ms=now_ms,
            signal_tag=signal_tag,
            parent_intent_id=parent_intent_id,
        )
        if confirmed and new_cid is not None:
            _finalize_confirmed(new_cid)
            return ZERO, ZERO, ZERO

        # CRITICAL EXEC-05: Old active stop is NEVER canceled when replacement fails.
        uncovered = self.engine.uncovered_protection_qty(symbol)
        stop_actions.append(
            ProtectiveStopAction(
                symbol=symbol,
                action=_classify_reject_action(uncovered),
                new_client_order_id=new_cid,
                old_client_order_id=old_cid,
                stop_px=effective_stop,
                qty=abs_pos,
                uncovered_qty_after=uncovered,
                detail=detail,
            )
        )

        if uncovered <= ZERO or not allow_recovery:
            return ZERO, ZERO, ZERO

        # F4 Bounded Recovery Step 1: retry protective stop placement ONCE if retryable.
        if retryable:
            confirmed_r, _retryable_r, retry_cid, retry_detail = self._submit_protective_stop_attempt(
                symbol=symbol,
                exit_side=exit_side,
                abs_pos=abs_pos,
                ref_px=ref_px,
                eff=eff,
                effective_stop=effective_stop,
                old_cid=old_cid,
                marks=marks,
                now_ms=now_ms,
                signal_tag=f"{signal_tag}:retry",
                parent_intent_id=parent_intent_id,
            )
            if confirmed_r and retry_cid is not None:
                _finalize_confirmed(retry_cid)
                return ZERO, ZERO, ZERO
            uncovered = self.engine.uncovered_protection_qty(symbol)
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action=_classify_reject_action(uncovered),
                    new_client_order_id=retry_cid,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=uncovered,
                    detail=f"RETRY_FAILED:{retry_detail}",
                )
            )

        # F4 Bounded Recovery Step 2: submit immediate EMERGENCY_REDUCE (reduce_only=True) for uncovered_qty.
        extra_fee = ZERO
        extra_slip = ZERO
        extra_turn = ZERO
        uncovered = self.engine.uncovered_protection_qty(symbol)
        if uncovered > ZERO:
            cur_pos = self.engine.positions.get(symbol, ZERO)
            reduce_qty = min(uncovered, abs(cur_pos))
            if reduce_qty > ZERO:
                reduce_side = -1 if cur_pos > ZERO else 1
                exec_sink = executed_orders if executed_orders is not None else []
                _ok_em, fee_e, slip_e, turn_e, _em_intent = self._execute_order(
                    phase="EMERGENCY_REDUCE",
                    symbol=symbol,
                    side=reduce_side,
                    intent_kind=IntentKind.EMERGENCY_REDUCE,
                    qty=reduce_qty,
                    ref_px=ref_px,
                    stop_px=ZERO,
                    eff=eff,
                    marks=marks,
                    now_ms=now_ms,
                    signal_tag=f"{signal_tag}:emreduce",
                    executed_orders=exec_sink,
                )
                extra_fee += fee_e
                extra_slip += slip_e
                extra_turn += turn_e

        uncovered_after = self.engine.uncovered_protection_qty(symbol)
        rem_pos = self.engine.positions.get(symbol, ZERO)
        if uncovered_after == ZERO:
            if rem_pos == ZERO:
                self._active_stop_px.pop(symbol, None)
                self._avg_entry_px.pop(symbol, None)
                if old_cid is not None:
                    canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                    if canceled:
                        self._clear_pending_cancel_stop(symbol, old_cid)
                    else:
                        self._record_pending_cancel_stop(symbol, old_cid)
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action="EMERGENCY_REDUCED",
                    new_client_order_id=None,
                    old_client_order_id=old_cid,
                    stop_px=old_ord.stop_px if (rem_pos != ZERO and old_ord is not None) else None,
                    qty=abs(rem_pos),
                    uncovered_qty_after=ZERO,
                    detail="UNCOVERED_QTY_CLOSED_BY_EMERGENCY_REDUCE",
                )
            )
            return extra_fee, extra_slip, extra_turn

        # F4 Step 3: Emergency reduction failed or left uncovered qty -> HALTED with UNCOVERED_PROTECTION_FAULT.
        halt_detail = f"{symbol}:uncovered_qty={format_canonical_decimal(uncovered_after)}"
        self.engine._trigger_halt(
            reason="UNCOVERED_PROTECTION_FAULT",
            now_ns=self._ns(now_ms),
            detail=halt_detail,
        )
        if faults is not None:
            faults.append(
                {
                    "severity": "CRITICAL",
                    "code": "UNCOVERED_PROTECTION_FAULT",
                    "symbol": symbol,
                    "uncovered_qty": format_canonical_decimal(uncovered_after),
                    "account_state": self.engine.account_state.value,
                    "detail": halt_detail,
                }
            )
        stop_actions.append(
            ProtectiveStopAction(
                symbol=symbol,
                action="HALTED_UNCOVERED_PROTECTION",
                new_client_order_id=None,
                old_client_order_id=old_cid,
                stop_px=effective_stop,
                qty=abs(rem_pos),
                uncovered_qty_after=uncovered_after,
                detail="UNCOVERED_PROTECTION_FAULT",
            )
        )
        return extra_fee, extra_slip, extra_turn

    @exact_decimal
    def _execute_order(
        self,
        *,
        phase: str,
        symbol: str,
        side: int,
        intent_kind: IntentKind,
        qty: Decimal,
        ref_px: Decimal,
        stop_px: Decimal,
        eff: EffectiveFilterSpec,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        executed_orders: list[RebalanceOrderRecord],
    ) -> tuple[bool, Decimal, Decimal, Decimal, str | None]:
        """Admit, submit, ACK, and book fills for one ENTRY / EXIT / FLATTEN order."""
        reduce_only = intent_kind in (
            IntentKind.EXIT,
            IntentKind.FLATTEN,
            IntentKind.EMERGENCY_REDUCE,
        )
        seq = self._next_seq()
        now_ns = self._ns(now_ms)

        if reduce_only:
            req_risk_usdt = ZERO
            intent_stop = ZERO
        else:
            # Match evaluate_order_sizing unit_risk exactly; add tiny epsilon so target_qty
            # governs raw_qty cleanly with zero Decimal division rounding drift.
            entry_px = ref_px * (ONE + Decimal(side) * self.impact_bps / BPS_SCALE)
            unit_risk = abs(entry_px - stop_px)
            require_contract(unit_risk > ZERO, "INVALID_STOP_UNIT_RISK", symbol)
            req_risk_usdt = qty * unit_risk + _RISK_EPSILON
            intent_stop = stop_px

        signal = SignalIntent(
            strategy_hash=self.manifest.spec_sha256,
            signal_id=f"{signal_tag}:{symbol}:{intent_kind.value}:{seq}",
            symbol=symbol,
            side=side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mark=marks.get(symbol, ref_px),
            decision_mid=ref_px,
            requested_risk_usdt=req_risk_usdt,
            target_qty=qty,
            stop_px=intent_stop,
            exit_policy_id="PORTFOLIO_REBALANCE_V4",
            sizing_policy_hash=self.manifest.spec_sha256,
            intent_kind=intent_kind,
            order_type=OrderType.MARKET,
            tif=TimeInForce.IOC,
            reduce_only=reduce_only,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            ttl_ms=None,
        )
        adm = self.engine.admit_and_reserve_order(
            signal=signal,
            filter_spec=eff,
            now_ns=now_ns,
            child_seq=seq,
            marks=marks,
            entry_impact_bps=self.impact_bps,
            entry_fee_bps=eff.taker_fee_bps,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
            return False, ZERO, ZERO, ZERO, None

        cid = adm.client_order_id
        self.engine.mark_submitted(cid, submit_ns=self._ns(now_ms))
        res = self.venue.submit_order(
            adm.order_request,
            ref_px=ref_px,
            filter_spec=eff,
            now_ms=now_ms,
        )
        if not res.accepted or res.order_state == OrderState.REJECTED:
            self.engine.on_order_reject(
                cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "VENUE_REJECTED",
            )
            executed_orders.append(
                RebalanceOrderRecord(
                    seq=len(executed_orders) + 1,
                    phase=phase,
                    symbol=symbol,
                    side=side,
                    intent_kind=intent_kind,
                    reduce_only=reduce_only,
                    client_order_id=cid,
                    qty=adm.order_request.qty,
                    ref_px=ref_px,
                    fill_px=None,
                    fee_usdt=ZERO,
                    slippage_usdt=ZERO,
                    stop_px=None if reduce_only else stop_px,
                    order_state=OrderState.REJECTED,
                )
            )
            return False, ZERO, ZERO, ZERO, adm.intent_id

        if res.order_state == OrderState.SUBMIT_UNKNOWN:
            self.engine.on_submit_unknown(
                cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "SUBMIT_UNKNOWN",
            )
            return False, ZERO, ZERO, ZERO, adm.intent_id

        ack_ns = self._ns(now_ms)
        self.engine.on_order_ack(
            cid,
            ack_ns=ack_ns,
            exchange_event_ns=res.exchange_event_ns or ack_ns,
        )

        total_fee = ZERO
        total_slippage = ZERO
        total_turnover = ZERO
        weighted_px_sum = ZERO
        total_filled = ZERO
        for fill in res.fills:
            prev_pos = self.engine.positions.get(fill.symbol, ZERO)
            recv_ns = self._ns(now_ms)
            self.engine.on_fill(fill, receive_ns=recv_ns, processing_ns=recv_ns)
            self._update_avg_entry_px(
                symbol=fill.symbol,
                prev_pos=prev_pos,
                fill_side=fill.side,
                fill_qty=fill.fill_qty,
                fill_px=fill.fill_px,
            )
            total_fee += fill.fee_usdt
            total_slippage += Decimal(side) * (fill.fill_px - ref_px) * fill.fill_qty
            total_turnover += fill.fill_qty * fill.fill_px
            weighted_px_sum += fill.fill_qty * fill.fill_px
            total_filled += fill.fill_qty

        avg_fill_px = (weighted_px_sum / total_filled) if total_filled > ZERO else None
        executed_orders.append(
            RebalanceOrderRecord(
                seq=len(executed_orders) + 1,
                phase=phase,
                symbol=symbol,
                side=side,
                intent_kind=intent_kind,
                reduce_only=reduce_only,
                client_order_id=cid,
                qty=adm.order_request.qty,
                ref_px=ref_px,
                fill_px=avg_fill_px,
                fee_usdt=total_fee,
                slippage_usdt=total_slippage,
                stop_px=None if reduce_only else stop_px,
                order_state=self.engine.orders[cid].state,
            )
        )
        return True, total_fee, total_slippage, total_turnover, adm.intent_id

    @exact_decimal
    def rebalance_decision(
        self,
        decision: PortfolioTargetDecisionV2,
        *,
        marks: Mapping[str, Decimal | str | int],
        atr_24h: Mapping[str, Decimal | None] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
        now_ms: int | None = None,
        cycle_key_ms: int | None = None,
        stop_extrema: Mapping[str, Any] | None = None,
        _commit_state: StrategyStateV2 | None = None,
    ) -> RebalanceCycleResult:
        """Translate a PortfolioTargetDecisionV2 onto ExecutionSafetyEngine with strict invariants."""
        require_contract(isinstance(decision, PortfolioTargetDecisionV2), "INVALID_PORTFOLIO_DECISION")
        require_contract(
            decision.strategy_id == self.manifest.strategy_id
            and decision.spec_sha256 == self.manifest.spec_sha256,
            "DECISION_MANIFEST_MISMATCH",
        )
        t_ms = decision.decision_ms if now_ms is None else require_exact_int(now_ms, "now_ms", minimum=1)
        require_contract(decision.decision_ms <= t_ms, "FUTURE_DECISION_TIMESTAMP")

        # F6: Validate ALL funding records BEFORE mutating any engine, venue, or daily state.
        validated_funding = _validate_funding_records(funding, t_ms)

        # Zero-tolerance leverage cap verification before any execution.
        max_gross_cap = min(
            self.profile.max_gross_leverage,
            decision.max_gross_leverage,
            DEFAULT_MAX_GROSS_LEVERAGE,
        )
        max_leg_cap = min(
            self.profile.max_leg_leverage,
            decision.max_leg_leverage,
            DEFAULT_MAX_LEG_LEVERAGE,
        )
        effective_weights: dict[str, Decimal] = {}
        gross_requested = ZERO
        for sym, raw_w in sorted(decision.target_weights.items()):
            w = ZERO if (self.profile.btc_policy == "exclude" and sym == "BTCUSDT") else raw_w
            require_contract(abs(w) <= max_leg_cap, "LEG_LEVERAGE_CAP_BREACH", sym)
            effective_weights[sym] = w
            gross_requested += abs(w)
        require_contract(gross_requested <= max_gross_cap, "GROSS_LEVERAGE_CAP_BREACH", str(gross_requested))

        # Parse marks for all manifest, decision, and currently held symbols.
        all_symbols = sorted(
            set(self.manifest.symbols)
            | set(effective_weights.keys())
            | {s for s, q in self.engine.positions.items() if q != ZERO}
        )
        parsed_marks: dict[str, Decimal] = {}
        for sym in all_symbols:
            require_contract(sym in marks, "MISSING_MARK_PRICE", sym)
            px = parse_strict_decimal(marks[sym], f"marks[{sym}]", positive=True)
            assert px is not None
            parsed_marks[sym] = px
        self.engine.last_marks.update(parsed_marks)
        self.latest_marks.update(parsed_marks)

        # Apply UTC midnight rollover if day advanced.
        utc_day = t_ms // DAY_MS
        if self.engine.last_utc_day is not None and utc_day > self.engine.last_utc_day:
            self.engine.on_utc_midnight_rollover(
                new_day_ns=self._ns(t_ms),
                marks=parsed_marks,
            )

        # Apply causal funding settlements before rebalancing (all records pre-validated above).
        cycle_funding = ZERO
        for f_ms, f_sym, f_rate_d, f_mark_d in validated_funding:
            pos_q = self.engine.positions.get(f_sym, ZERO)
            if pos_q == ZERO:
                continue
            cashflow = -pos_q * f_mark_d * f_rate_d
            f_ns = self._ns(f_ms)
            rec = ObservedFundingRecord(
                settlement_id=f"fund:{f_sym}:{f_ms}",
                symbol=f_sym,
                settlement_ns=f_ns,
                signed_position_qty=pos_q,
                funding_rate=f_rate_d,
                mark_px=f_mark_d,
                mark_available_ns=f_ns,
                observed_funding=cashflow,
            )
            if self.engine.on_funding_settlement(rec):
                if isinstance(self.venue, SimulatedTakerVenue):
                    self.venue.apply_funding(rec)
                cycle_funding += cashflow

        # Optional F1 stop-trigger replay before planning this cycle.
        if stop_extrema is not None:
            self.check_stop_triggers(stop_extrema, now_ms=t_ms)

        equity_before = self.engine.marked_nav(parsed_marks)
        require_contract(equity_before > ZERO, "NONPOSITIVE_EQUITY")

        daily = self.daily_stats.get(utc_day)
        if daily is None:
            daily = _DailyStats(
                utc_day=utc_day,
                start_equity_usdt=equity_before,
                end_equity_usdt=equity_before,
            )
            self.daily_stats[utc_day] = daily
        daily.funding_usdt += cycle_funding
        key_ms = decision.decision_ms if cycle_key_ms is None else cycle_key_ms
        daily.cycles[str(key_ms)] = decision.decision_sha256

        # Plan Phase 1 (REDUCE_ONLY exits) and Phase 2 (ENTRY orders) across all symbols.
        # ZERO cross-bar residual debt: each bar translates target_weights * equity / ref_px freshly.
        suppressed_events: list[UnfillableSuppressedEvent] = []
        deadband_held: list[str] = []
        executed_orders: list[RebalanceOrderRecord] = []
        stop_actions: list[ProtectiveStopAction] = []
        faults: list[dict[str, Any]] = []

        # F4: Retry canceling any previously refused old protective stops first.
        self._retry_pending_cancel_stops(now_ms=t_ms, stop_actions=stop_actions)

        # Planned actions keyed by symbol:
        # phase1_exits: (sym, exit_side, exit_qty, is_full_close, eff)
        # phase2_entries: (sym, entry_side, target_abs_qty, is_add_delta, eff, target_w)
        phase1_exits: list[tuple[str, int, Decimal, bool, EffectiveFilterSpec]] = []
        phase2_entries: list[tuple[str, int, Decimal, bool, EffectiveFilterSpec, Decimal]] = []
        filters_by_sym: dict[str, EffectiveFilterSpec] = {}
        atr_map = atr_24h or {}
        cur_gross_weight = sum(
            (abs(self.engine.positions.get(s, ZERO)) * parsed_marks[s] / equity_before for s in all_symbols),
            ZERO,
        )

        for sym in all_symbols:
            ref_px = parsed_marks[sym]
            eff = self.filter_resolver(sym, t_ms)
            cur_qty = self.engine.positions.get(sym, ZERO)
            w = effective_weights.get(sym, ZERO)

            if eff is None:
                if cur_qty != ZERO and w == ZERO:
                    # F5: Never silently skip an open position targeting 0 when filter is unavailable!
                    faults.append(
                        {
                            "severity": "ERROR",
                            "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                            "symbol": sym,
                            "target_weight": "0",
                            "remaining_qty": format_canonical_decimal(cur_qty),
                            "detail": "filter_resolver returned None for open position targeting zero",
                        }
                    )
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                            action="EXIT_BLOCKED_HOLD_PROTECTED",
                            target_weight=ZERO,
                            equity_usdt=equity_before,
                            ref_px=ref_px,
                            raw_qty=abs(cur_qty),
                            floored_qty=ZERO,
                            raw_notional_usdt=abs(cur_qty) * ref_px,
                            floored_notional_usdt=ZERO,
                            min_qty=ZERO,
                            step_size=ZERO,
                            min_notional=ZERO,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=ZERO,
                        ),
                        daily,
                        suppressed_events,
                    )
                elif w != ZERO:
                    raw_not = abs(w) * equity_before
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="FILTER_UNAVAILABLE",
                            action="STAY_FLAT" if cur_qty == ZERO else "HOLD_EXISTING",
                            target_weight=w,
                            equity_usdt=equity_before,
                            ref_px=ref_px,
                            raw_qty=raw_not / ref_px,
                            floored_qty=ZERO,
                            raw_notional_usdt=raw_not,
                            floored_notional_usdt=ZERO,
                            min_qty=ZERO,
                            step_size=ZERO,
                            min_notional=ZERO,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=ZERO,
                        ),
                        daily,
                        suppressed_events,
                    )
                continue

            filters_by_sym[sym] = eff
            cur_sign = 1 if cur_qty > ZERO else (-1 if cur_qty < ZERO else 0)
            cur_weight = (cur_qty * ref_px) / equity_before

            # Case 0: Target weight is zero -> full REDUCE_ONLY close (never blocked by deadband/min_notional).
            if w == ZERO:
                if cur_qty != ZERO:
                    phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                continue

            target_sign = 1 if w > ZERO else -1
            same_dir = cur_qty != ZERO and cur_sign == target_sign
            is_flip = cur_qty != ZERO and cur_sign != target_sign

            # Deadband check for same-direction resizes (never suppresses opens, flips, or full closes;
            # never blocks risk reduction if held position exceeds max_leg_cap or portfolio exceeds max_gross_cap).
            if same_dir and abs(cur_weight) <= max_leg_cap and cur_gross_weight <= max_gross_cap:
                tol = max(self.profile.deadband_abs, self.profile.deadband_rel * abs(cur_weight))
                if tol > ZERO and abs(w - cur_weight) <= tol:
                    deadband_held.append(sym)
                    continue

            # Compute strict ROUND_FLOOR target qty from target_weights[sym] * equity_usdt / ref_px.
            raw_target_notional = abs(w) * equity_before
            raw_target_qty = raw_target_notional / ref_px
            floored_target_abs = floor_qty_to_grid(raw_target_qty, eff.effective_grid)
            floored_target_notional = floored_target_abs * ref_px
            min_notional_floor = eff.min_notional * self.profile.min_notional_buffer

            below_min_qty = floored_target_abs < eff.min_qty or floored_target_abs <= ZERO
            below_min_notional = (
                self.profile.min_notional_aware and floored_target_notional < min_notional_floor
            )

            if below_min_qty or below_min_notional:
                reason = "BELOW_MIN_QTY" if below_min_qty else "BELOW_MIN_NOTIONAL_BUFFER"
                if is_flip:
                    # Close stale opposite position via REDUCE_ONLY, suppress unfillable opposite ENTRY.
                    phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                    action = "CLOSE_OPPOSITE_AND_SUPPRESS_ENTRY"
                elif cur_qty == ZERO:
                    action = "STAY_FLAT"
                else:
                    action = "HOLD_EXISTING"
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason=reason,
                        action=action,
                        target_weight=w,
                        equity_usdt=equity_before,
                        ref_px=ref_px,
                        raw_qty=raw_target_qty,
                        floored_qty=floored_target_abs,
                        raw_notional_usdt=raw_target_notional,
                        floored_notional_usdt=floored_target_notional,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            # Target is fillable on grid & above min_notional * buffer.
            if cur_qty == ZERO:
                phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
            elif is_flip:
                # Direction flip: REDUCE_ONLY full exit FIRST, then opposite ENTRY SECOND.
                phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
            else:
                # Same direction resize: shrink or add.
                cur_abs = abs(cur_qty)
                if floored_target_abs < cur_abs:
                    shrink_qty = floor_qty_to_grid(cur_abs - floored_target_abs, eff.effective_grid)
                    if shrink_qty >= eff.min_qty:
                        is_full = shrink_qty >= cur_abs
                        phase1_exits.append(
                            (sym, -cur_sign, min(shrink_qty, cur_abs), is_full, eff)
                        )
                elif floored_target_abs > cur_abs:
                    add_raw = floored_target_abs - cur_abs
                    add_qty = floor_qty_to_grid(add_raw, eff.effective_grid)
                    add_notional = add_qty * ref_px
                    add_below_qty = add_qty < eff.min_qty or add_qty <= ZERO
                    add_below_not = (
                        self.profile.min_notional_aware and add_notional < min_notional_floor
                    )
                    if add_below_qty or add_below_not:
                        self._record_suppressed(
                            UnfillableSuppressedEvent(
                                symbol=sym,
                                decision_ms=decision.decision_ms,
                                reason=(
                                    "ADD_DELTA_BELOW_MIN_QTY"
                                    if add_below_qty
                                    else "ADD_DELTA_BELOW_MIN_NOTIONAL_BUFFER"
                                ),
                                action="HOLD_EXISTING",
                                target_weight=w,
                                equity_usdt=equity_before,
                                ref_px=ref_px,
                                raw_qty=add_raw,
                                floored_qty=add_qty,
                                raw_notional_usdt=add_raw * ref_px,
                                floored_notional_usdt=add_notional,
                                min_qty=eff.min_qty,
                                step_size=eff.lot_step,
                                min_notional=eff.min_notional,
                                min_notional_buffer=self.profile.min_notional_buffer,
                                min_notional_floor_usdt=min_notional_floor,
                            ),
                            daily,
                            suppressed_events,
                        )
                    else:
                        phase2_entries.append((sym, target_sign, add_qty, True, eff, w))

        signal_tag = f"reb:{decision.decision_ms}:{self.cycle_count + 1}"
        cycle_fees = ZERO
        cycle_slippage = ZERO
        cycle_turnover = ZERO
        touched_symbols: set[str] = set()

        # --- PHASE 1: ALL REDUCE_ONLY EXITS FIRST (shrinks, full closes, flip close legs) ---
        for sym, exit_side, exit_qty, is_full, eff in phase1_exits:
            ref_px = parsed_marks[sym]
            ok, fee_u, slip_u, turn_u, intent_id = self._execute_order(
                phase="REDUCE_ONLY_EXIT",
                symbol=sym,
                side=exit_side,
                intent_kind=IntentKind.EXIT,
                qty=exit_qty,
                ref_px=ref_px,
                stop_px=ZERO,
                eff=eff,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                executed_orders=executed_orders,
            )
            if ok:
                cycle_fees += fee_u
                cycle_slippage += slip_u
                cycle_turnover += turn_u
                touched_symbols.add(sym)
                rem_pos = self.engine.positions.get(sym, ZERO)
                open_exits = self._open_exit_order_ids(sym)
                if rem_pos == ZERO:
                    # Cancel obsolete protective stop now that position is flat.
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=ZERO,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn
                    if is_full and open_exits:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "FLATTEN_INCOMPLETE",
                                "symbol": sym,
                                "remaining_qty": "0",
                                "open_exit_order_ids": list(open_exits),
                                "detail": "OPEN_EXIT_ORDERS_PENDING",
                            }
                        )
                else:
                    if is_full:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "PARTIAL_EXIT",
                                "symbol": sym,
                                "remaining_qty": format_canonical_decimal(rem_pos),
                                "open_exit_order_ids": list(open_exits),
                                "detail": "FLATTEN_INCOMPLETE",
                            }
                        )
                    # Partial shrink: preserve existing stop (tighten only on liq-safety cap violation).
                    rem_side = 1 if rem_pos > ZERO else -1
                    cur_nav = self.engine.marked_nav(parsed_marks)
                    leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
                    old_cid = self._active_stop_order_id(sym)
                    old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
                    new_stop = self._compute_target_stop(
                        symbol=sym,
                        side=rem_side,
                        ref_px=ref_px,
                        eff=eff,
                        atr_24h=atr_map.get(sym),
                        leverage=max(ONE, leg_lev),
                        decision_stop=decision.catastrophe_stops.get(sym),
                        existing_stop=old_stop,
                    )
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=new_stop,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn

        # --- PHASE 2: ALL ENTRIES / ADDITIONS SECOND (with zero-tolerance leverage & EXEC-05 SL) ---
        # Pre-estimate conservative total Phase-2 fee+slippage drag so post-fill realized leg and
        # gross leverage NEVER breach <=0.95 / <=1.85 even after taker fees reduce NAV.
        remaining_cost_by_idx: list[Decimal] = []
        for sym, _entry_side, req_qty, _is_add, eff, _target_w in phase2_entries:
            cost_rate = (eff.taker_fee_bps + self.impact_bps) / BPS_SCALE
            remaining_cost_by_idx.append(req_qty * parsed_marks[sym] * cost_rate)

        for idx_p2, (sym, entry_side, req_qty, _is_add, eff, target_w) in enumerate(phase2_entries):
            if (
                self.engine.account_state
                in (AccountState.HALTED, AccountState.REDUCE_ONLY, AccountState.DISABLED)
                or self.engine.has_uncovered_protection()
            ):
                break
            ref_px = parsed_marks[sym]
            cur_nav = self.engine.marked_nav(parsed_marks)
            if cur_nav <= ZERO:
                break

            # Fail closed on direction flip if Phase-1 REDUCE_ONLY_EXIT did not flatten the opposite leg.
            cur_pos = self.engine.positions.get(sym, ZERO)
            if cur_pos != ZERO and (
                (cur_pos > ZERO and entry_side < 0) or (cur_pos < ZERO and entry_side > 0)
            ):
                min_notional_floor = eff.min_notional * self.profile.min_notional_buffer
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason="OPPOSITE_POSITION_NOT_FLAT",
                        action="SUPPRESSED_OPPOSITE_EXIT_INCOMPLETE",
                        target_weight=target_w,
                        equity_usdt=cur_nav,
                        ref_px=ref_px,
                        raw_qty=req_qty,
                        floored_qty=ZERO,
                        raw_notional_usdt=req_qty * ref_px,
                        floored_notional_usdt=ZERO,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            # Fail closed if a stale opposite-direction protective stop failed to cancel after close.
            if cur_pos == ZERO:
                stale_opposite_stop = any(
                    (ord_obj := self.engine.orders.get(cid)) is not None
                    and ord_obj.state not in TERMINAL_ORDER_STATES
                    and ord_obj.side == entry_side
                    for cid in self.engine.active_protection_by_symbol.get(sym, ())
                )
                if stale_opposite_stop:
                    min_notional_floor = eff.min_notional * self.profile.min_notional_buffer
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="STALE_OPPOSITE_STOP_PENDING_CANCEL",
                            action="SUPPRESSED_STALE_OPPOSITE_STOP",
                            target_weight=target_w,
                            equity_usdt=cur_nav,
                            ref_px=ref_px,
                            raw_qty=req_qty,
                            floored_qty=ZERO,
                            raw_notional_usdt=req_qty * ref_px,
                            floored_notional_usdt=ZERO,
                            min_qty=eff.min_qty,
                            step_size=eff.lot_step,
                            min_notional=eff.min_notional,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=min_notional_floor,
                        ),
                        daily,
                        suppressed_events,
                    )
                    continue

            # Reserve estimated execution cost of this and remaining Phase-2 entries from NAV denominator.
            rem_cost = sum(remaining_cost_by_idx[idx_p2:], ZERO)
            eff_nav = cur_nav - rem_cost
            if eff_nav <= ZERO:
                break

            # Enforce zero-tolerance leg (<=0.95) and gross (<=1.85) leverage caps against post-cost NAV.
            held_notional = sum(
                (abs(q) * parsed_marks[s] for s, q in self.engine.positions.items() if q != ZERO),
                ZERO,
            )
            cur_sym_notional = abs(cur_pos) * ref_px
            max_add_notional_leg = max(ZERO, max_leg_cap * eff_nav - cur_sym_notional)
            max_add_notional_gross = max(ZERO, max_gross_cap * eff_nav - held_notional)
            max_add_notional = min(max_add_notional_leg, max_add_notional_gross)
            cap_qty = floor_qty_to_grid(max_add_notional / ref_px, eff.effective_grid)
            entry_qty = min(req_qty, cap_qty)
            min_notional_floor = eff.min_notional * self.profile.min_notional_buffer

            if entry_qty < eff.min_qty or (
                self.profile.min_notional_aware and entry_qty * ref_px < min_notional_floor
            ):
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason=(
                            "LEVERAGE_CAP_TRIMMED_BELOW_MIN_FLOOR"
                            if cap_qty < req_qty
                            else "BELOW_MIN_NOTIONAL_BUFFER"
                        ),
                        action="SUPPRESSED_AT_ENTRY_PHASE",
                        target_weight=target_w,
                        equity_usdt=cur_nav,
                        ref_px=ref_px,
                        raw_qty=req_qty,
                        floored_qty=entry_qty,
                        raw_notional_usdt=req_qty * ref_px,
                        floored_notional_usdt=entry_qty * ref_px,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            old_cid = self._active_stop_order_id(sym) if cur_pos != ZERO else None
            old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
            proj_leg_lev = (cur_sym_notional + entry_qty * ref_px) / cur_nav
            entry_px_est = ref_px * (ONE + Decimal(entry_side) * self.impact_bps / BPS_SCALE)
            proj_avg_entry: Decimal | None = None
            if cur_pos != ZERO:
                cur_avg = self._avg_entry_px.get(sym) or ref_px
                proj_avg_entry = (abs(cur_pos) * cur_avg + entry_qty * entry_px_est) / (
                    abs(cur_pos) + entry_qty
                )
            else:
                proj_avg_entry = entry_px_est
            stop_px = self._compute_target_stop(
                symbol=sym,
                side=entry_side,
                ref_px=ref_px,
                eff=eff,
                atr_24h=atr_map.get(sym),
                leverage=max(ONE, proj_leg_lev),
                decision_stop=decision.catastrophe_stops.get(sym),
                existing_stop=old_stop,
                projected_avg_entry_px=proj_avg_entry,
            )
            if cur_pos == ZERO:
                violates_init, init_cap = self._stop_violates_liquidation_cap(
                    side=entry_side,
                    stop_px=stop_px,
                    avg_entry_px=entry_px_est,
                    leverage=max(ONE, proj_leg_lev),
                    eff=eff,
                )
                if violates_init:
                    stop_px = max(stop_px, init_cap) if entry_side == 1 else min(stop_px, init_cap)
            # Protective sanity: stop must lie strictly on the protective side of reference/entry price.
            if (ref_px - stop_px) * entry_side <= ZERO or (entry_px_est - stop_px) * entry_side <= ZERO:
                continue

            ok, fee_u, slip_u, turn_u, intent_id = self._execute_order(
                phase="ENTRY",
                symbol=sym,
                side=entry_side,
                intent_kind=IntentKind.ENTRY,
                qty=entry_qty,
                ref_px=ref_px,
                stop_px=stop_px,
                eff=eff,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                executed_orders=executed_orders,
            )
            if ok:
                cycle_fees += fee_u
                cycle_slippage += slip_u
                cycle_turnover += turn_u
                touched_symbols.add(sym)
                # EXEC-05: Immediately place or atomically replace confirmed PROTECTIVE_STOP
                # covering full net position BEFORE admitting any subsequent symbol's ENTRY.
                e_fee, e_slip, e_turn = self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=stop_px,
                    marks=parsed_marks,
                    now_ms=t_ms,
                    signal_tag=signal_tag,
                    stop_actions=stop_actions,
                    parent_intent_id=intent_id,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                cycle_fees += e_fee
                cycle_slippage += e_slip
                cycle_turnover += e_turn

        # --- PHASE 3: PROTECTIVE STOP MAINTENANCE ON UNCHANGED OPEN POSITIONS (F1 NON-RATCHETING) ---
        for sym in all_symbols:
            if sym in touched_symbols:
                continue
            pos = self.engine.positions.get(sym, ZERO)
            if pos == ZERO:
                if self._active_stop_order_id(sym) is not None and sym in filters_by_sym:
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=parsed_marks[sym],
                        eff=filters_by_sym[sym],
                        stop_px=ZERO,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn
                continue
            eff = filters_by_sym.get(sym)
            if eff is None:
                continue
            ref_px = parsed_marks[sym]
            pos_side = 1 if pos > ZERO else -1
            cur_nav = self.engine.marked_nav(parsed_marks)
            leg_lev = (abs(pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
            old_cid = self._active_stop_order_id(sym)
            old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
            uncovered_now = self.engine.uncovered_protection_qty(sym)
            avg_entry = self._avg_entry_px.get(sym) or ref_px

            if old_cid is not None and old_stop is not None:
                violates_liq, cap_stop = self._stop_violates_liquidation_cap(
                    side=pos_side,
                    stop_px=old_stop,
                    avg_entry_px=avg_entry,
                    leverage=max(ONE, leg_lev),
                    eff=eff,
                )
                if uncovered_now == ZERO and not violates_liq:
                    # F1: Retain confirmed full-coverage stop untouched (zero hourly ratcheting!).
                    self._active_stop_px[sym] = old_stop
                    stop_actions.append(
                        ProtectiveStopAction(
                            symbol=sym,
                            action="RETAINED",
                            new_client_order_id=None,
                            old_client_order_id=old_cid,
                            stop_px=old_stop,
                            qty=abs(pos),
                            uncovered_qty_after=ZERO,
                            detail="EXISTING_STOP_RETAINED_NON_RATCHETING",
                        )
                    )
                    continue
                target_stop = (
                    (max(old_stop, cap_stop) if pos_side == 1 else min(old_stop, cap_stop))
                    if violates_liq
                    else old_stop
                )
            else:
                target_stop = self._compute_target_stop(
                    symbol=sym,
                    side=pos_side,
                    ref_px=ref_px,
                    eff=eff,
                    atr_24h=atr_map.get(sym),
                    leverage=max(ONE, leg_lev),
                    decision_stop=decision.catastrophe_stops.get(sym),
                    existing_stop=old_stop,
                )

            if (ref_px - target_stop) * pos_side > ZERO or uncovered_now > ZERO:
                e_fee, e_slip, e_turn = self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=target_stop,
                    marks=parsed_marks,
                    now_ms=t_ms,
                    signal_tag=signal_tag,
                    stop_actions=stop_actions,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                cycle_fees += e_fee
                cycle_slippage += e_slip
                cycle_turnover += e_turn

        equity_after = self.engine.marked_nav(parsed_marks)
        positions_after = {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        realized_weights: dict[str, Decimal] = {}
        gross_lev = ZERO
        max_leg_lev = ZERO
        for sym in all_symbols:
            q = positions_after.get(sym, ZERO)
            rw = (q * parsed_marks[sym] / equity_after) if equity_after > ZERO else ZERO
            realized_weights[sym] = rw
            gross_lev += abs(rw)
            max_leg_lev = max(max_leg_lev, abs(rw))

        daily.end_equity_usdt = equity_after
        daily.fees_usdt += cycle_fees
        daily.slippage_usdt += cycle_slippage
        daily.turnover_usdt += cycle_turnover
        daily.orders_executed += len(executed_orders)

        self.cycle_count += 1
        self.last_decision_ms = decision.decision_ms
        self.latest_decision = {
            **decision.to_canonical_dict(),
            "as_of_ms": decision.decision_ms,
            "equity_after_usdt": format_canonical_decimal(equity_after),
            "realized_weights": {
                s: format_canonical_decimal(w) for s, w in sorted(realized_weights.items())
            },
            "marks": {s: format_canonical_decimal(p) for s, p in sorted(parsed_marks.items())},
            "suppressed_count": len(suppressed_events),
        }

        if _commit_state is not None:
            self.state = _commit_state

        return RebalanceCycleResult(
            strategy_id=self.manifest.strategy_id,
            strategy_version=self.manifest.strategy_version,
            spec_sha256=self.manifest.spec_sha256,
            decision_ms=decision.decision_ms,
            decision_sha256=decision.decision_sha256,
            equity_before_usdt=equity_before,
            equity_after_usdt=equity_after,
            fees_usdt=cycle_fees,
            slippage_usdt=cycle_slippage,
            funding_usdt=cycle_funding,
            turnover_usdt=cycle_turnover,
            executed_orders=tuple(executed_orders),
            protective_stop_actions=tuple(stop_actions),
            suppressed=tuple(suppressed_events),
            deadband_held=tuple(sorted(deadband_held)),
            positions_after=MappingProxyType(positions_after),
            realized_weights_after=MappingProxyType(realized_weights),
            gross_leverage_after=gross_lev,
            max_leg_leverage_after=max_leg_lev,
            uncovered_protection_qty=self.engine.total_uncovered_protection_qty(),
            state_sha256=self.state.state_sha256 if self.state is not None else None,
            account_state=self.engine.account_state,
            pending_cancel_stop_ids=self._pending_cancel_snapshot(),
            faults=tuple(faults),
        )

    @exact_decimal
    def run_cycle(
        self,
        frame: CrossAssetFrameV2,
        *,
        marks: Mapping[str, Decimal | str | int] | None = None,
        atr_24h: Mapping[str, Decimal | str | int] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
        stop_extrema: Mapping[str, Any] | None = None,
    ) -> RebalanceCycleResult:
        """Evaluate PortfolioPluginV2 causally on frame, advance StrategyStateV2, and rebalance."""
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_CROSS_ASSET_FRAME_V2")
        if self.last_decision_ms is not None:
            require_contract(
                frame.bar_cutoff_ms > self.last_decision_ms,
                "STALE_PORTFOLIO_CYCLE",
                f"cutoff={frame.bar_cutoff_ms}<=last={self.last_decision_ms}",
            )
        # F6: Fail closed on future/invalid funding BEFORE advancing plugin/strategy state.
        _validate_funding_records(funding, frame.cycle_ms)

        all_syms = tuple(
            sorted(set(self.manifest.symbols) | {s for s, q in self.engine.positions.items() if q != ZERO})
        )
        resolved_marks = _extract_marks_from_frame(frame, all_syms, marks)
        resolved_atr = _estimate_atr_24h_from_frame(frame, all_syms, atr_24h)

        filter_specs_map: dict[str, dict[str, Decimal]] = {}
        for sym in self.manifest.symbols:
            eff = self.filter_resolver(sym, frame.bar_cutoff_ms)
            if eff is not None:
                filter_specs_map[sym] = {
                    "step_size": eff.lot_step,
                    "min_qty": eff.min_qty,
                    "min_notional": eff.min_notional,
                    "tick_size": eff.tick_size,
                    "min_notional_buffer": self.profile.min_notional_buffer,
                }

        prior_state = self.state or self.plugin.initial_state(frame.cycle_ms)
        require_contract(
            prior_state.symbol == PORTFOLIO_STATE_SYMBOL
            and prior_state.spec_sha256 == self.manifest.spec_sha256,
            "PORTFOLIO_STATE_IDENTITY_MISMATCH",
        )
        cur_positions = MappingProxyType(
            {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        )
        # Keep signal evaluation capital-tier-agnostic (matching PortfolioShadowLaneV2) so
        # PortfolioRebalancer owns honest ROUND_FLOOR + min_notional*buffer suppression and
        # Live vs Shadow 4-way attribution preserves exact 100% signal parity.
        decision = self.plugin.evaluate_portfolio_v2(
            frame,
            state=prior_state,
            positions=cur_positions,
            equity_usdt=None,
            filter_specs=filter_specs_map,
        )
        require_contract(isinstance(decision, PortfolioTargetDecisionV2), "INVALID_PORTFOLIO_DECISION")
        next_state = decision.next_state or prior_state
        require_contract(
            next_state.symbol == PORTFOLIO_STATE_SYMBOL
            and next_state.strategy_id == self.manifest.strategy_id
            and next_state.strategy_version == self.manifest.strategy_version
            and next_state.spec_sha256 == self.manifest.spec_sha256,
            "NEXT_STATE_IDENTITY_MISMATCH",
        )
        require_contract(
            next_state.state_version >= prior_state.state_version
            and next_state.updated_ms >= prior_state.updated_ms
            and next_state.updated_ms <= frame.cycle_ms,
            "NON_MONOTONIC_PORTFOLIO_STATE",
        )
        return self.rebalance_decision(
            decision,
            marks=resolved_marks,
            atr_24h=resolved_atr,
            funding=funding,
            now_ms=frame.cycle_ms,
            cycle_key_ms=frame.bar_cutoff_ms,
            stop_extrema=stop_extrema,
            _commit_state=next_state,
        )

    @exact_decimal
    def flatten_all(
        self,
        *,
        now_ms: int,
        marks: Mapping[str, Decimal | str | int] | None = None,
    ) -> FlattenResult:
        """Close all open portfolio positions via REDUCE_ONLY FLATTEN with honest F5 verification."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        resolved_marks: dict[str, Decimal] = dict(self.engine.last_marks)
        resolved_marks.update(self.latest_marks)
        if marks is not None:
            for sym, px in marks.items():
                parsed = parse_strict_decimal(px, f"marks[{sym}]", positive=True)
                assert parsed is not None
                resolved_marks[sym] = parsed

        flattened: list[str] = []
        executed_orders: list[RebalanceOrderRecord] = []
        stop_actions: list[ProtectiveStopAction] = []
        faults: list[dict[str, Any]] = []
        symbol_statuses: dict[str, FlattenSymbolStatus] = {}

        self._retry_pending_cancel_stops(now_ms=now_ms, stop_actions=stop_actions)

        for sym, qty in sorted(self.engine.positions.items()):
            if qty == ZERO:
                continue
            eff = self.filter_resolver(sym, now_ms)
            if eff is None:
                # F5: Never silently skip! Record blocking fault & preserve existing protection.
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                        "symbol": sym,
                        "remaining_qty": format_canonical_decimal(qty),
                        "detail": "filter_resolver returned None during flatten_all",
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                    initial_qty=qty,
                    remaining_qty=qty,
                    open_exit_order_ids=self._open_exit_order_ids(sym),
                    detail="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                )
                continue
            ref_px = resolved_marks.get(sym)
            if ref_px is None or ref_px <= ZERO:
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "MARK_UNAVAILABLE_EXIT_BLOCKED",
                        "symbol": sym,
                        "remaining_qty": format_canonical_decimal(qty),
                        "detail": "missing positive mark price during flatten_all",
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="MARK_UNAVAILABLE_EXIT_BLOCKED",
                    initial_qty=qty,
                    remaining_qty=qty,
                    open_exit_order_ids=self._open_exit_order_ids(sym),
                    detail="MARK_UNAVAILABLE_EXIT_BLOCKED",
                )
                continue

            exit_side = -1 if qty > ZERO else 1
            _ok, _, _, _, intent_id = self._execute_order(
                phase="FLATTEN",
                symbol=sym,
                side=exit_side,
                intent_kind=IntentKind.FLATTEN,
                qty=abs(qty),
                ref_px=ref_px,
                stop_px=ZERO,
                eff=eff,
                marks=resolved_marks,
                now_ms=now_ms,
                signal_tag=f"flatten:{now_ms}",
                executed_orders=executed_orders,
            )

            # F5: Verify ACTUAL position == ZERO AND zero open/pending exit orders before FLATTENED!
            rem_pos = self.engine.positions.get(sym, ZERO)
            open_exits = self._open_exit_order_ids(sym)
            if rem_pos == ZERO and not open_exits:
                flattened.append(sym)
                self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=ZERO,
                    marks=resolved_marks,
                    now_ms=now_ms,
                    signal_tag=f"flatten:{now_ms}",
                    stop_actions=stop_actions,
                    parent_intent_id=intent_id,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="FLATTENED",
                    initial_qty=qty,
                    remaining_qty=ZERO,
                    open_exit_order_ids=(),
                    detail="VERIFIED_FLAT",
                )
            else:
                if rem_pos != ZERO:
                    # Preserve/resize protective stop covering residual abs(rem_pos).
                    rem_side = 1 if rem_pos > ZERO else -1
                    cur_nav = self.engine.marked_nav(resolved_marks)
                    leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
                    old_cid = self._active_stop_order_id(sym)
                    old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
                    new_stop = self._compute_target_stop(
                        symbol=sym,
                        side=rem_side,
                        ref_px=ref_px,
                        eff=eff,
                        atr_24h=None,
                        leverage=max(ONE, leg_lev),
                        decision_stop=None,
                        existing_stop=old_stop,
                    )
                    self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=new_stop,
                        marks=resolved_marks,
                        now_ms=now_ms,
                        signal_tag=f"flatten:{now_ms}",
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                        allow_recovery=False,
                    )
                status_label = (
                    "PARTIAL_EXIT"
                    if (rem_pos != ZERO and abs(rem_pos) < abs(qty))
                    else "FLATTEN_INCOMPLETE"
                )
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "FLATTEN_INCOMPLETE",
                        "status": status_label,
                        "symbol": sym,
                        "initial_qty": format_canonical_decimal(qty),
                        "remaining_qty": format_canonical_decimal(rem_pos),
                        "open_exit_order_ids": list(open_exits),
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status=status_label,
                    initial_qty=qty,
                    remaining_qty=rem_pos,
                    open_exit_order_ids=open_exits,
                    detail="FLATTEN_INCOMPLETE",
                )

        outstanding = {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        all_flat = (
            len(outstanding) == 0
            and len(faults) == 0
            and all(st.status == "FLATTENED" for st in symbol_statuses.values())
        )
        return FlattenResult(
            flattened_symbols=tuple(flattened),
            all_flattened=all_flat,
            outstanding_positions=MappingProxyType(outstanding),
            symbol_statuses=MappingProxyType(symbol_statuses),
            faults=tuple(faults),
            executed_orders=tuple(executed_orders),
            protective_stop_actions=tuple(stop_actions),
            pending_cancel_stop_ids=self._pending_cancel_snapshot(),
        )

    def record_restart(self, now_ms: int) -> None:
        """Track process restart count on the active UTC day for 4-way attribution."""
        utc_day = require_exact_int(now_ms, "now_ms", minimum=1) // DAY_MS
        daily = self.daily_stats.get(utc_day)
        if daily is not None:
            daily.restart_count += 1

    def checkpoint(self) -> dict[str, Any]:
        """Build JSON-canonical restart-safe checkpoint including StrategyStateV2 & F7 profile."""
        active_stops: dict[str, dict[str, Any]] = {}
        for sym in sorted(self.engine.positions):
            if self.engine.positions[sym] == ZERO:
                continue
            cid = self._active_stop_order_id(sym)
            if cid is not None:
                o = self.engine.orders[cid]
                active_stops[sym] = {
                    "client_order_id": cid,
                    "stop_px": format_canonical_decimal(o.stop_px),
                    "qty": format_canonical_decimal(o.remaining_qty),
                }
        eff_prof_dict = self.profile.to_canonical_dict()
        eff_prof_sha = canonical_sha256(eff_prof_dict)
        return {
            "kind": REBALANCER_CHECKPOINT_KIND,
            "schema_version": REBALANCER_CHECKPOINT_SCHEMA,
            "strategy_id": self.manifest.strategy_id,
            "strategy_version": self.manifest.strategy_version,
            "spec_sha256": self.manifest.spec_sha256,
            "artifact_sha256": self.manifest.artifact_sha256,
            "initial_cash_usdt": format_canonical_decimal(self.engine.config.initial_cash),
            "manifest": self.manifest.to_canonical_dict(),
            "effective_execution_profile": eff_prof_dict,
            "effective_execution_profile_sha256": eff_prof_sha,
            "avg_entry_px": {
                s: format_canonical_decimal(p) for s, p in sorted(self._avg_entry_px.items())
            },
            "pending_cancel_stop_ids": {
                s: list(cids)
                for s, cids in sorted(self.pending_cancel_stop_ids.items())
                if cids
            },
            "state_json": self.state.to_json() if self.state is not None else None,
            "state_sha256": self.state.state_sha256 if self.state is not None else None,
            "last_decision_ms": self.last_decision_ms,
            "child_seq": self.child_seq,
            "cycle_count": self.cycle_count,
            "active_stops": active_stops,
            "latest_decision": self.latest_decision,
            "latest_marks": {
                s: format_canonical_decimal(p) for s, p in sorted(self.latest_marks.items())
            },
            "suppressed_counts": dict(sorted(self.suppressed_counts.items())),
            "recent_suppressed": list(self.recent_suppressed[-_MAX_RECENT_SUPPRESSED:]),
            "daily_stats": {
                str(day): stats.to_dict() for day, stats in sorted(self.daily_stats.items())
            },
        }

    def restore(
        self,
        data: Mapping[str, Any],
        *,
        execution_profile: ExecutionProfileSpecV2 | None = None,
    ) -> None:
        """Restore checkpoint fail-closed, verifying manifest hashes, F7 execution profile, and state."""
        require_contract(isinstance(data, Mapping), "INVALID_REBALANCER_CHECKPOINT")
        require_contract(
            data.get("kind") == REBALANCER_CHECKPOINT_KIND
            and data.get("schema_version") == REBALANCER_CHECKPOINT_SCHEMA,
            "INVALID_REBALANCER_CHECKPOINT_SCHEMA",
        )
        require_contract(
            data.get("spec_sha256") == self.manifest.spec_sha256
            and data.get("artifact_sha256") == self.manifest.artifact_sha256
            and data.get("strategy_id") == self.manifest.strategy_id,
            "REBALANCER_MANIFEST_MISMATCH",
        )

        # F7: Restore & verify effective execution profile overrides across restart.
        caller_override = (
            execution_profile if execution_profile is not None else self._explicit_execution_profile
        )
        raw_eff_prof = data.get("effective_execution_profile")
        if raw_eff_prof is not None:
            ckpt_profile = ExecutionProfileSpecV2.from_mapping(raw_eff_prof)
            expected_prof_sha = canonical_sha256(ckpt_profile.to_canonical_dict())
            raw_prof_sha = data.get("effective_execution_profile_sha256")
            if raw_prof_sha is not None and raw_prof_sha != expected_prof_sha:
                raise StrategyContractError(
                    "CHECKPOINT_EXECUTION_PROFILE_MISMATCH",
                    f"expected_sha={expected_prof_sha}!=actual_sha={raw_prof_sha}",
                )
            require_contract(
                ckpt_profile.max_gross_leverage <= DEFAULT_MAX_GROSS_LEVERAGE,
                "GROSS_LEVERAGE_CAP_BREACH",
                str(ckpt_profile.max_gross_leverage),
            )
            require_contract(
                ckpt_profile.max_leg_leverage <= DEFAULT_MAX_LEG_LEVERAGE,
                "LEG_LEVERAGE_CAP_BREACH",
                str(ckpt_profile.max_leg_leverage),
            )
            if caller_override is not None:
                if caller_override != ckpt_profile:
                    raise StrategyContractError(
                        "CHECKPOINT_EXECUTION_PROFILE_MISMATCH",
                        f"override_sha={canonical_sha256(caller_override.to_canonical_dict())[:12]}"
                        f"!=checkpoint_sha={expected_prof_sha[:12]}",
                    )
                self.profile = caller_override
            else:
                self.profile = ckpt_profile

        raw_state = data.get("state_json")
        if raw_state is not None:
            restored_state = StrategyStateV2.from_json(
                raw_state, expected_sha256=data.get("state_sha256")
            )
            require_contract(
                restored_state.symbol == PORTFOLIO_STATE_SYMBOL
                and restored_state.spec_sha256 == self.manifest.spec_sha256,
                "PORTFOLIO_STATE_IDENTITY_MISMATCH",
            )
            self.state = restored_state
        else:
            self.state = None

        self.last_decision_ms = data.get("last_decision_ms")
        max_order_seq = max((o.child_seq for o in self.engine.orders.values()), default=0)
        self.child_seq = max(int(data.get("child_seq", 0)), max_order_seq)
        self.cycle_count = int(data.get("cycle_count", 0))
        self.latest_decision = (
            dict(data["latest_decision"]) if isinstance(data.get("latest_decision"), Mapping) else None
        )
        self.latest_marks = {
            str(s): parse_decimal(p, name=f"latest_marks[{s}]")
            for s, p in (data.get("latest_marks") or {}).items()
        }
        self.engine.last_marks.update(self.latest_marks)
        self.suppressed_counts = {
            str(s): int(c) for s, c in (data.get("suppressed_counts") or {}).items()
        }
        self.recent_suppressed = list(data.get("recent_suppressed") or [])
        self.daily_stats = {
            int(day): _DailyStats.from_dict(stats)
            for day, stats in (data.get("daily_stats") or {}).items()
        }
        self._active_stop_px = {}
        for sym, info in (data.get("active_stops") or {}).items():
            if isinstance(info, Mapping) and info.get("stop_px") is not None:
                self._active_stop_px[str(sym)] = parse_decimal(
                    info["stop_px"], name=f"active_stops[{sym}]"
                )
        self._avg_entry_px = {
            str(sym): parse_decimal(px, name=f"avg_entry_px[{sym}]")
            for sym, px in (data.get("avg_entry_px") or {}).items()
            if px is not None
        }
        self._reconcile_avg_entry_px_from_engine()

        self.pending_cancel_stop_ids = {}
        for sym, raw_cids in (data.get("pending_cancel_stop_ids") or {}).items():
            if isinstance(raw_cids, Sequence) and not isinstance(raw_cids, (str, bytes)):
                live_cids = [
                    str(cid)
                    for cid in raw_cids
                    if (o := self.engine.orders.get(str(cid))) is not None
                    and o.state not in TERMINAL_ORDER_STATES
                ]
                if live_cids:
                    self.pending_cancel_stop_ids[str(sym)] = live_cids

        if self._owns_venue and isinstance(self.venue, SimulatedTakerVenue):
            self.venue.sync_from_engine(self.engine)

    def save_checkpoint(self, checkpoint_path: Path, *, ledger_jsonl_path: Path | None = None) -> None:
        """Atomically persist checkpoint JSON (and optional JSONL ledger snapshot) for recovery."""
        ckpt_path = Path(checkpoint_path)
        ckpt_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = ckpt_path.with_suffix(ckpt_path.suffix + ".tmp")
        tmp_path.write_text(canonical_encode(self.checkpoint()), encoding="utf-8")
        tmp_path.replace(ckpt_path)
        if ledger_jsonl_path is not None:
            l_path = Path(ledger_jsonl_path)
            if self.engine.ledger._jsonl_path is None or l_path.resolve() != self.engine.ledger._jsonl_path.resolve():
                l_path.parent.mkdir(parents=True, exist_ok=True)
                l_tmp = l_path.with_suffix(l_path.suffix + ".tmp")
                l_tmp.write_text(serialize_ledger_to_jsonl(self.engine.ledger), encoding="utf-8")
                l_tmp.replace(l_path)

    @classmethod
    def restore_from_files(
        cls,
        loaded: LoadedPortfolioPlugin | PortfolioPluginV2,
        *,
        checkpoint_path: Path,
        ledger_jsonl_path: Path,
        config: SafetyEngineConfig | None = None,
        venue: RebalanceVenueAdapter | None = None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        execution_profile: ExecutionProfileSpecV2 | None = None,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
    ) -> PortfolioRebalancer:
        """Restore engine from JSONL ledger + checkpoint JSON ready for EXEC-08 recovery."""
        raw = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
        manifest = loaded.manifest if isinstance(loaded, LoadedPortfolioPlugin) else loaded.manifest_v2
        init_cash = parse_decimal(raw.get("initial_cash_usdt", "500"), name="initial_cash_usdt")
        eng_cfg = config or build_portfolio_safety_config(
            manifest,
            run_id=f"v4-{manifest.strategy_id}-{manifest.spec_sha256[:8]}",
            sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            initial_cash=init_cash,
        )
        engine = ExecutionSafetyEngine.restore_from_jsonl(eng_cfg, Path(ledger_jsonl_path))
        sync_engine_event_counter(engine)
        rebalancer = cls(
            loaded,
            engine=engine,
            venue=venue,
            filter_resolver=filter_resolver,
            execution_profile=execution_profile,
            initial_cash=init_cash,
            impact_bps=impact_bps,
        )
        rebalancer.restore(raw, execution_profile=execution_profile)
        return rebalancer

    def build_observed_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        """Return observed account snapshot for EXEC-08 reconciliation."""
        if isinstance(self.venue, SimulatedTakerVenue):
            return self.venue.query_account_snapshot(checkpoint_ns=checkpoint_ns)
        open_orders = tuple(
            ObservedOrderSnapshot(
                client_order_id=o.client_order_id,
                symbol=o.symbol,
                side=o.side,
                order_state=o.state,
                original_qty=o.original_qty,
                cumulative_filled_qty=o.cumulative_filled_qty,
                remaining_qty=o.remaining_qty,
                order_px=o.order_px,
                reduce_only=o.reduce_only,
                intent_kind=o.intent_kind,
                exchange_event_ns=checkpoint_ns,
                order_type=o.order_type,
                stop_px=o.stop_px,
            )
            for o in sorted(self.engine.orders.values(), key=lambda x: x.client_order_id)
            if o.state not in TERMINAL_ORDER_STATES
        )
        return ObservedAccountSnapshot(
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.engine.connection_epoch + 1,
            cash=self.engine.cash,
            total_fees_usdt=self.engine.total_fees_usdt,
            positions={s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO},
            open_orders=open_orders,
        )


def sync_engine_event_counter(engine: ExecutionSafetyEngine) -> None:
    """Restore monotonic event counter above persisted ledger event IDs after restart."""
    max_counter = max(
        engine._event_counter,
        len(engine.ledger.order_events)
        + len(engine.ledger.reconciliation_events)
        + len(engine.ledger.risk_state_events),
    )
    for eid in (
        [e.event_id for e in engine.ledger.order_events]
        + [e.reconcile_id for e in engine.ledger.reconciliation_events]
        + [e.event_id for e in engine.ledger.risk_state_events]
    ):
        tail = eid.rsplit("_", 1)[-1]
        if tail.isdigit():
            max_counter = max(max_counter, int(tail))
    engine._event_counter = max_counter


def serialize_ledger_to_jsonl(ledger: ExecutionEventLedger) -> str:
    """Serialize ExecutionEventLedger into JSONL compatible with ExecutionEventLedger.from_jsonl."""
    lines: list[str] = []
    for ev in ledger.intent_events:
        lines.append(canonical_json({"event_stream": "intent_events", "payload": ev}))

    streams = {
        "order_events": iter(ledger.order_events),
        "fill_events": iter(ledger.fill_events),
        "risk_state_events": iter(ledger.risk_state_events),
    }
    for stream_name in ledger.processing_streams:
        ev = next(streams[stream_name])
        lines.append(canonical_json({"event_stream": stream_name, "payload": ev}))

    for ev in ledger.markout_events:
        lines.append(canonical_json({"event_stream": "markout_events", "payload": ev}))
    for ev in ledger.funding_events:
        lines.append(canonical_json({"event_stream": "funding_events", "payload": ev}))
    for ev in ledger.reconciliation_events:
        lines.append(canonical_json({"event_stream": "reconciliation_events", "payload": ev}))
    return ("\n".join(lines) + "\n") if lines else ""


def load_ledger_from_jsonl_text(jsonl_text: str) -> ExecutionEventLedger:
    """Pure-stdlib helper restoring ExecutionEventLedger from in-memory JSONL lines."""
    ledger = ExecutionEventLedger()
    for raw_line in jsonl_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rec = json.loads(line)
        stream = rec.get("event_stream") or rec.get("table")
        payload = rec["payload"]
        if stream == "intent_events":
            ledger.append_intent(IntentEvent(**payload))
        elif stream == "order_events":
            ledger.append_order(OrderEvent(**payload))
        elif stream == "fill_events":
            ledger.append_fill(FillEvent(**payload))
        elif stream == "markout_events":
            ledger.append_markout(MarkoutEvent(**payload))
        elif stream == "funding_events":
            ledger.append_funding(FundingEvent(**payload))
        elif stream == "reconciliation_events":
            ledger.append_reconciliation(ReconciliationEvent(**payload))
        elif stream == "risk_state_events":
            ledger.append_risk_state(RiskStateEvent(**payload))
    return ledger


__all__ = [
    "DEFAULT_REBALANCE_IMPACT_BPS",
    "REBALANCER_CHECKPOINT_KIND",
    "REBALANCER_CHECKPOINT_SCHEMA",
    "FlattenResult",
    "FlattenSymbolStatus",
    "PortfolioRebalancer",
    "ProtectiveStopAction",
    "RebalanceCycleResult",
    "RebalanceOrderRecord",
    "RebalanceVenueAdapter",
    "SimulatedTakerVenue",
    "UnfillableSuppressedEvent",
    "VenueOrderResult",
    "build_portfolio_safety_config",
    "load_ledger_from_jsonl_text",
    "serialize_ledger_to_jsonl",
    "sync_engine_event_counter",
]
