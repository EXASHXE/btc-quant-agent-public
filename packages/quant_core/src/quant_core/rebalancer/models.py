"""Pure-stdlib models, constants, config, and frame helpers for PortfolioRebalancer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from ..execution_kernel import (
    ZERO,
    ExecutionSinkKind,
    IntentKind,
    ObservedFillRecord,
    OrderState,
    SafetyEngineConfig,
    exact_decimal,
    parse_decimal,
)
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    CandidateManifestV2,
)
from ..strategy_contracts import require_contract
from ..strategy_v2 import (
    CrossAssetFrameV2,
    format_canonical_decimal,
    parse_strict_decimal,
)

REBALANCER_CHECKPOINT_KIND = "PORTFOLIO_REBALANCER_V4"
REBALANCER_CHECKPOINT_SCHEMA = "QUANT_PORTFOLIO_REBALANCER_CHECKPOINT_V1"
DEFAULT_REBALANCE_IMPACT_BPS = Decimal("2.0")
_RISK_EPSILON = Decimal("0.000000000001")
_MAX_RECENT_SUPPRESSED = 250
_MAX_DAILY_STATS_DAYS = 14


@dataclass(frozen=True, slots=True)
class VenueOrderResult:
    """Deterministic venue acknowledgement + immediate fills (if market/taker)."""

    accepted: bool
    order_state: OrderState
    fills: tuple[ObservedFillRecord, ...] = ()
    reject_reason: str | None = None
    exchange_event_ns: int | None = None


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
    account_state: Any  # AccountState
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
