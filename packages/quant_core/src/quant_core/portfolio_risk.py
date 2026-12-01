"""Deterministic portfolio-aware Fixed-R risk budgeting and position sizing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import re
from typing import Literal

from quant_transport.routes import is_symbol

from .account_context import AccountRiskSnapshotV1, OpenOrderSnapshotV1, PositionSnapshotV1
from .monitoring_contracts import DECIMAL_PATTERN

SIZING_SCHEMA = "QUANT_POSITION_SIZING_V1"
MIN_PER_TRADE_RISK_PCT = Decimal("0.02")
MAX_PER_TRADE_RISK_PCT = Decimal("0.04")
MIN_PORTFOLIO_RISK_PCT = Decimal("0.06")
MAX_PORTFOLIO_RISK_PCT = Decimal("0.10")
DEFAULT_CLUSTER = "CRYPTO_USD_M"
_DECIMAL = re.compile(DECIMAL_PATTERN)
_PROTECTIVE_STOP_TYPES = frozenset({
    "STOP",
    "STOP_MARKET",
    "TRAILING_STOP_MARKET",
    "CONDITIONAL_STOP",
    "ALGO_STOP",
    "ALGO_STOP_MARKET",
})
_ACTIVE_ORDER_STATUSES = frozenset({"NEW", "PARTIALLY_FILLED", "WORKING"})


def _dec(value: Decimal | str | int) -> Decimal:
    if type(value) is bool:
        raise ValueError("RISK_DECIMAL_INVALID")
    if isinstance(value, Decimal):
        number = value
    elif type(value) is int:
        number = Decimal(value)
    elif type(value) is str and _DECIMAL.fullmatch(value) is not None:
        number = Decimal(value)
    else:
        raise ValueError("RISK_DECIMAL_INVALID")
    if not number.is_finite():
        raise ValueError("RISK_DECIMAL_INVALID")
    return number


def _text(number: Decimal, quant: Decimal | None = Decimal("0.00000001")) -> str:
    val = number.quantize(quant, rounding=ROUND_HALF_EVEN) if quant is not None else number
    if val == 0:
        return "0"
    rendered = format(val, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


@dataclass(frozen=True, slots=True)
class OwnerRiskPolicy:
    """Owner V2.1 Fixed-R defaults and hard ceilings."""

    per_trade_risk_pct: Decimal = Decimal("0.02")
    max_portfolio_risk_pct: Decimal = Decimal("0.06")
    correlated_cluster_risk_pct: Decimal = Decimal("0.04")
    fee_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("5")
    max_leverage_cap: Decimal = Decimal("5")
    liquidation_buffer_ratio: Decimal = Decimal("1.5")
    maintenance_margin_rate: Decimal = Decimal("0.005")
    unprotected_position_risk_pct: Decimal = Decimal("0.05")

    def __post_init__(self):
        per_trade = _dec(self.per_trade_risk_pct)
        max_port = _dec(self.max_portfolio_risk_pct)
        cluster = _dec(self.correlated_cluster_risk_pct)
        fee = _dec(self.fee_bps)
        slip = _dec(self.slippage_bps)
        lev = _dec(self.max_leverage_cap)
        liq_buf = _dec(self.liquidation_buffer_ratio)
        mmr = _dec(self.maintenance_margin_rate)
        unprot = _dec(self.unprotected_position_risk_pct)
        if not (MIN_PER_TRADE_RISK_PCT <= per_trade <= MAX_PER_TRADE_RISK_PCT):
            raise ValueError("INVALID_PER_TRADE_RISK_PCT")
        if not (MIN_PORTFOLIO_RISK_PCT <= max_port <= MAX_PORTFOLIO_RISK_PCT):
            raise ValueError("INVALID_MAX_PORTFOLIO_RISK_PCT")
        if not (Decimal(0) < cluster <= max_port):
            raise ValueError("INVALID_CORRELATED_CLUSTER_RISK_PCT")
        if fee < 0 or fee > Decimal("100") or slip < 0 or slip > Decimal("200"):
            raise ValueError("INVALID_COST_BPS")
        if lev <= 0 or lev > Decimal("20"):
            raise ValueError("INVALID_MAX_LEVERAGE_CAP")
        if liq_buf < Decimal("1") or liq_buf > Decimal("10"):
            raise ValueError("INVALID_LIQUIDATION_BUFFER_RATIO")
        if mmr < 0 or mmr >= Decimal("0.25"):
            raise ValueError("INVALID_MAINTENANCE_MARGIN_RATE")
        if unprot <= 0 or unprot > Decimal("1"):
            raise ValueError("INVALID_UNPROTECTED_POSITION_RISK_PCT")
        object.__setattr__(self, "per_trade_risk_pct", per_trade)
        object.__setattr__(self, "max_portfolio_risk_pct", max_port)
        object.__setattr__(self, "correlated_cluster_risk_pct", cluster)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "slippage_bps", slip)
        object.__setattr__(self, "max_leverage_cap", lev)
        object.__setattr__(self, "liquidation_buffer_ratio", liq_buf)
        object.__setattr__(self, "maintenance_margin_rate", mmr)
        object.__setattr__(self, "unprotected_position_risk_pct", unprot)


@dataclass(frozen=True, slots=True)
class InstrumentConstraints:
    step_size: Decimal
    tick_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_qty: Decimal | None = None

    def __post_init__(self):
        step = _dec(self.step_size)
        tick = _dec(self.tick_size)
        min_q = _dec(self.min_qty)
        min_n = _dec(self.min_notional)
        max_q = _dec(self.max_qty) if self.max_qty is not None else None
        if step <= 0 or tick <= 0 or min_q <= 0 or min_n <= 0:
            raise ValueError("INVALID_INSTRUMENT_CONSTRAINTS")
        if max_q is not None and max_q < min_q:
            raise ValueError("INVALID_INSTRUMENT_CONSTRAINTS")
        object.__setattr__(self, "step_size", step)
        object.__setattr__(self, "tick_size", tick)
        object.__setattr__(self, "min_qty", min_q)
        object.__setattr__(self, "min_notional", min_n)
        object.__setattr__(self, "max_qty", max_q)


@dataclass(frozen=True, slots=True)
class PositionSizingV1:
    status: Literal["OK", "SIZING_UNAVAILABLE"]
    reason_code: str
    symbol: str | None
    direction: str | None
    quantity: str | None
    notional_usdt: str | None
    actual_risk_usdt: str | None
    effective_risk_budget_usdt: str | None
    per_trade_budget_usdt: str | None
    existing_portfolio_risk_usdt: str | None
    remaining_portfolio_risk_budget_usdt: str | None
    existing_cluster_risk_usdt: str | None
    correlated_cluster_budget_usdt: str | None
    estimated_margin_usdt: str | None
    post_trade_leverage: str | None
    binding_constraint: str | None
    included_position_symbols: tuple[str, ...] = ()
    schema: Literal["QUANT_POSITION_SIZING_V1"] = SIZING_SCHEMA

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["included_position_symbols"] = list(self.included_position_symbols)
        return data


def _unavailable(
    reason_code: str,
    *,
    symbol: str | None = None,
    direction: str | None = None,
    per_trade_budget: Decimal | None = None,
    existing_portfolio_risk: Decimal | None = None,
    remaining_portfolio_budget: Decimal | None = None,
    existing_cluster_risk: Decimal | None = None,
    correlated_cluster_budget: Decimal | None = None,
    effective_risk_budget: Decimal | None = None,
    included_symbols: tuple[str, ...] = (),
) -> PositionSizingV1:
    return PositionSizingV1(
        status="SIZING_UNAVAILABLE",
        reason_code=reason_code,
        symbol=symbol,
        direction=direction,
        quantity=None,
        notional_usdt=None,
        actual_risk_usdt=None,
        effective_risk_budget_usdt=_text(effective_risk_budget) if effective_risk_budget is not None else None,
        per_trade_budget_usdt=_text(per_trade_budget) if per_trade_budget is not None else None,
        existing_portfolio_risk_usdt=_text(existing_portfolio_risk) if existing_portfolio_risk is not None else None,
        remaining_portfolio_risk_budget_usdt=(
            _text(remaining_portfolio_budget) if remaining_portfolio_budget is not None else None
        ),
        existing_cluster_risk_usdt=_text(existing_cluster_risk) if existing_cluster_risk is not None else None,
        correlated_cluster_budget_usdt=(
            _text(correlated_cluster_budget) if correlated_cluster_budget is not None else None
        ),
        estimated_margin_usdt=None,
        post_trade_leverage=None,
        binding_constraint=None,
        included_position_symbols=included_symbols,
    )


def _position_direction(position: PositionSnapshotV1) -> str:
    if position.side in ("LONG", "SHORT"):
        return position.side
    return "LONG" if Decimal(position.position_qty) > 0 else "SHORT"


def _matching_protective_stop(
    position: PositionSnapshotV1,
    direction: str,
    open_orders: Sequence[OpenOrderSnapshotV1],
    position_stops: Mapping[str, Decimal | str] | None,
) -> Decimal | None:
    expected_order_side = "SELL" if direction == "LONG" else "BUY"
    mark = Decimal(position.mark_price)
    exchange_stops: list[Decimal] = []
    for order in open_orders:
        if (order.symbol == position.symbol
                and order.side == expected_order_side
                and order.reduce_only
                and order.status in _ACTIVE_ORDER_STATUSES
                and order.order_type in _PROTECTIVE_STOP_TYPES
                and order.stop_price is not None):
            stop = Decimal(order.stop_price)
            if (direction == "LONG" and stop < mark) or (direction == "SHORT" and stop > mark):
                exchange_stops.append(stop)
            elif (direction == "LONG" and stop >= mark) or (direction == "SHORT" and stop <= mark):
                # Stop is already at or beyond break-even/mark (in-profit or breached).
                exchange_stops.append(stop)
    if exchange_stops:
        # Most conservative protective stop (farthest adverse stop among active protective stops).
        return min(exchange_stops) if direction == "LONG" else max(exchange_stops)
    if position_stops and position.symbol in position_stops and position_stops[position.symbol] is not None:
        return _dec(position_stops[position.symbol])
    return None


def estimate_position_open_risk_usdt(
    position: PositionSnapshotV1,
    *,
    policy: OwnerRiskPolicy,
    open_orders: Sequence[OpenOrderSnapshotV1] = (),
    position_stops: Mapping[str, Decimal | str] | None = None,
) -> Decimal:
    """Compute open risk in USDT for any nonzero position (in-universe or off-universe)."""
    direction = _position_direction(position)
    qty = abs(Decimal(position.position_qty))
    mark = Decimal(position.mark_price)
    notional = abs(Decimal(position.notional_usdt))
    one_side_rate = (policy.fee_bps + policy.slippage_bps) / Decimal(10_000)

    with localcontext() as ctx:
        ctx.prec = 64
        stop = _matching_protective_stop(position, direction, open_orders, position_stops)
        if stop is not None:
            adverse = (mark - stop) if direction == "LONG" else (stop - mark)
            price_loss = max(Decimal(0), adverse) * qty
            exit_cost = stop * qty * one_side_rate
            return min(notional, price_loss + exit_cost)
        # No verified protective stop -> conservative unprotected risk estimate.
        fallback_risk = notional * policy.unprotected_position_risk_pct + notional * one_side_rate
        if position.liquidation_price is not None:
            liq = Decimal(position.liquidation_price)
            liq_dist = abs(mark - liq) * qty
            if liq_dist > 0:
                return min(notional, max(fallback_risk, min(liq_dist, notional)))
        return min(notional, fallback_risk)


def size_position_fixed_r(
    *,
    account: AccountRiskSnapshotV1 | None,
    positions: Sequence[PositionSnapshotV1] | None,
    symbol: str,
    direction: str,
    entry_price: Decimal | str | None,
    stop_price: Decimal | str | None,
    instrument: InstrumentConstraints | None,
    policy: OwnerRiskPolicy | None = None,
    open_orders: Sequence[OpenOrderSnapshotV1] = (),
    position_stops: Mapping[str, Decimal | str] | None = None,
    cluster_map: Mapping[str, str] | None = None,
) -> PositionSizingV1:
    """Compute deterministic Fixed-R quantity across the full portfolio (R01).

    Fails closed returning SIZING_UNAVAILABLE whenever account snapshot is
    UNAVAILABLE_LOCKED, STALE, or required inputs are missing or invalid.
    """
    if not isinstance(policy, OwnerRiskPolicy):
        return _unavailable("INVALID_RISK_POLICY", symbol=symbol if isinstance(symbol, str) else None)
    if not is_symbol(symbol) or direction not in ("LONG", "SHORT"):
        return _unavailable("INVALID_ORDER_PARAMS", symbol=symbol if isinstance(symbol, str) else None)
    if not isinstance(account, AccountRiskSnapshotV1):
        return _unavailable("ACCOUNT_SNAPSHOT_MISSING", symbol=symbol, direction=direction)
    if account.freshness == "UNAVAILABLE_LOCKED":
        return _unavailable("ACCOUNT_UNAVAILABLE_LOCKED", symbol=symbol, direction=direction)
    if account.freshness != "FRESH":
        return _unavailable("ACCOUNT_STALE", symbol=symbol, direction=direction)
    if positions is None:
        return _unavailable("POSITIONS_SNAPSHOT_MISSING", symbol=symbol, direction=direction)
    if not all(isinstance(row, PositionSnapshotV1) for row in positions):
        return _unavailable("POSITIONS_SNAPSHOT_INVALID", symbol=symbol, direction=direction)
    if account.open_position_count and len(positions) < account.open_position_count:
        return _unavailable("POSITIONS_SNAPSHOT_INCOMPLETE", symbol=symbol, direction=direction)
    if not isinstance(instrument, InstrumentConstraints):
        return _unavailable("INVALID_INSTRUMENT_CONSTRAINTS", symbol=symbol, direction=direction)
    if entry_price is None or stop_price is None:
        return _unavailable("MISSING_ENTRY_OR_STOP", symbol=symbol, direction=direction)

    try:
        equity = _dec(account.total_equity_usdt)
        available_margin = _dec(account.available_margin_usdt)
        account_gross = _dec(account.gross_exposure_usdt)
        entry = _dec(entry_price)
        stop = _dec(stop_price)
    except (ValueError, InvalidOperation):
        return _unavailable("INVALID_NUMERIC_INPUT", symbol=symbol, direction=direction)

    if equity <= 0 or available_margin <= 0:
        return _unavailable("INSUFFICIENT_EQUITY_OR_MARGIN", symbol=symbol, direction=direction)
    if entry <= 0 or stop <= 0:
        return _unavailable("INVALID_STOP_OR_ENTRY", symbol=symbol, direction=direction)
    if (direction == "LONG" and not stop < entry) or (direction == "SHORT" and not stop > entry):
        return _unavailable("INVALID_STOP_SIDE", symbol=symbol, direction=direction)
    if abs(entry - stop) < instrument.tick_size:
        return _unavailable("STOP_WITHIN_ONE_TICK", symbol=symbol, direction=direction)

    clusters = cluster_map or {}
    target_cluster = clusters.get(symbol, DEFAULT_CLUSTER)
    included_symbols = tuple(sorted({pos.symbol for pos in positions}))

    with localcontext() as ctx:
        ctx.prec = 64
        existing_portfolio_risk = Decimal(0)
        existing_cluster_risk = Decimal(0)
        positions_gross = Decimal(0)

        # Full-Portfolio Scope (R01): include ALL nonzero positions, including off-universe symbols.
        for pos in positions:
            pos_notional = abs(Decimal(pos.notional_usdt))
            if pos_notional == 0:
                continue
            positions_gross += pos_notional
            pos_risk = estimate_position_open_risk_usdt(
                pos, policy=policy, open_orders=open_orders, position_stops=position_stops,
            )
            existing_portfolio_risk += pos_risk
            pos_dir = _position_direction(pos)
            pos_cluster = clusters.get(pos.symbol, DEFAULT_CLUSTER)
            if pos_cluster == target_cluster and pos_dir == direction:
                existing_cluster_risk += pos_risk

        current_gross = max(account_gross, positions_gross)
        per_trade_budget = equity * policy.per_trade_risk_pct
        max_portfolio_budget = equity * policy.max_portfolio_risk_pct
        remaining_portfolio_budget = max(Decimal(0), max_portfolio_budget - existing_portfolio_risk)
        max_cluster_budget = equity * policy.correlated_cluster_risk_pct
        correlated_cluster_budget = max(Decimal(0), max_cluster_budget - existing_cluster_risk)
        effective_risk_budget = min(per_trade_budget, remaining_portfolio_budget, correlated_cluster_budget)

        if effective_risk_budget <= 0:
            code = (
                "PORTFOLIO_RISK_BUDGET_EXHAUSTED"
                if remaining_portfolio_budget <= 0
                else "CLUSTER_RISK_BUDGET_EXHAUSTED"
            )
            return _unavailable(
                code,
                symbol=symbol,
                direction=direction,
                per_trade_budget=per_trade_budget,
                existing_portfolio_risk=existing_portfolio_risk,
                remaining_portfolio_budget=remaining_portfolio_budget,
                existing_cluster_risk=existing_cluster_risk,
                correlated_cluster_budget=correlated_cluster_budget,
                effective_risk_budget=effective_risk_budget,
                included_symbols=included_symbols,
            )

        one_side_rate = (policy.fee_bps + policy.slippage_bps) / Decimal(10_000)
        stop_distance = abs(entry - stop)
        unit_risk_usdt = stop_distance + (entry + stop) * one_side_rate
        qty_by_risk = effective_risk_budget / unit_risk_usdt

        # Portfolio leverage ceiling
        max_notional_by_leverage = max(Decimal(0), equity * policy.max_leverage_cap - current_gross)
        qty_by_leverage = max_notional_by_leverage / entry

        # Available margin constraint (initial margin at max_leverage_cap + entry cost reserve)
        margin_factor = (Decimal(1) / policy.max_leverage_cap) + one_side_rate
        max_notional_by_margin = available_margin / margin_factor
        qty_by_margin = max_notional_by_margin / entry

        # Liquidation safety buffer constraint
        stop_pct = stop_distance / entry
        liq_cushion = min(equity, available_margin)
        required_equity_fraction = stop_pct * policy.liquidation_buffer_ratio + policy.maintenance_margin_rate
        max_notional_by_liq = liq_cushion / required_equity_fraction
        qty_by_liq = max_notional_by_liq / entry

        candidates: list[tuple[Decimal, str]] = [
            (
                qty_by_risk,
                "PER_TRADE_RISK_BUDGET"
                if effective_risk_budget == per_trade_budget
                else (
                    "PORTFOLIO_RISK_BUDGET"
                    if effective_risk_budget == remaining_portfolio_budget
                    else "CLUSTER_RISK_BUDGET"
                ),
            ),
            (qty_by_leverage, "LEVERAGE_CAP"),
            (qty_by_margin, "AVAILABLE_MARGIN"),
            (qty_by_liq, "LIQUIDATION_BUFFER"),
        ]
        if instrument.max_qty is not None:
            candidates.append((instrument.max_qty, "INSTRUMENT_MAX_QTY"))

        constrained_qty, binding = min(candidates, key=lambda pair: pair[0])
        if constrained_qty <= 0:
            return _unavailable(
                f"{binding}_EXHAUSTED",
                symbol=symbol,
                direction=direction,
                per_trade_budget=per_trade_budget,
                existing_portfolio_risk=existing_portfolio_risk,
                remaining_portfolio_budget=remaining_portfolio_budget,
                existing_cluster_risk=existing_cluster_risk,
                correlated_cluster_budget=correlated_cluster_budget,
                effective_risk_budget=effective_risk_budget,
                included_symbols=included_symbols,
            )

        # Deterministic floor to exchange step_size (never round up risk).
        steps = (constrained_qty / instrument.step_size).to_integral_value(rounding=ROUND_FLOOR)
        rounded_qty = steps * instrument.step_size
        if rounded_qty < instrument.min_qty:
            return _unavailable(
                "BELOW_MIN_QTY",
                symbol=symbol,
                direction=direction,
                per_trade_budget=per_trade_budget,
                existing_portfolio_risk=existing_portfolio_risk,
                remaining_portfolio_budget=remaining_portfolio_budget,
                existing_cluster_risk=existing_cluster_risk,
                correlated_cluster_budget=correlated_cluster_budget,
                effective_risk_budget=effective_risk_budget,
                included_symbols=included_symbols,
            )

        notional = rounded_qty * entry
        if notional < instrument.min_notional:
            return _unavailable(
                "BELOW_MIN_NOTIONAL",
                symbol=symbol,
                direction=direction,
                per_trade_budget=per_trade_budget,
                existing_portfolio_risk=existing_portfolio_risk,
                remaining_portfolio_budget=remaining_portfolio_budget,
                existing_cluster_risk=existing_cluster_risk,
                correlated_cluster_budget=correlated_cluster_budget,
                effective_risk_budget=effective_risk_budget,
                included_symbols=included_symbols,
            )

        actual_risk = rounded_qty * unit_risk_usdt
        est_margin = notional / policy.max_leverage_cap
        post_leverage = (current_gross + notional) / equity

        return PositionSizingV1(
            status="OK",
            reason_code="SIZED_OK",
            symbol=symbol,
            direction=direction,
            quantity=_text(rounded_qty, quant=None),
            notional_usdt=_text(notional),
            actual_risk_usdt=_text(actual_risk),
            effective_risk_budget_usdt=_text(effective_risk_budget),
            per_trade_budget_usdt=_text(per_trade_budget),
            existing_portfolio_risk_usdt=_text(existing_portfolio_risk),
            remaining_portfolio_risk_budget_usdt=_text(remaining_portfolio_budget),
            existing_cluster_risk_usdt=_text(existing_cluster_risk),
            correlated_cluster_budget_usdt=_text(correlated_cluster_budget),
            estimated_margin_usdt=_text(est_margin),
            post_trade_leverage=_text(post_leverage),
            binding_constraint=binding,
            included_position_symbols=included_symbols,
        )
