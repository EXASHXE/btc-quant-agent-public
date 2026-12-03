"""Deterministic USD-M trade order planner and tick/lot validator (TRADE-01B).

Implements the locked planner surface from TRADE_EXECUTION_CONTRACT.md (§3, §4):
- OrderLegV1, OrderPlanV1, OrderPlanValidationV1
- Deterministic Decimal tick/lot normalization
- Risk direction (INCREASING / REDUCING), estimated_fee, estimated_risk_r
- account_mode, position_mode, deterministic plan_sha256, valid, rejection_reasons
- Partial-fill protective TP/SL sizing and reduce-only/capped reduction safety
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
import re
from typing import Any

from .model import digest

PLAN_SCHEMA = "QUANT_TRADE_ORDER_PLAN_V1"
ZERO = Decimal("0")
ONE = Decimal("1")
DEFAULT_RISK_FRACTION_OF_EQUITY = Decimal("0.01")

_DECIMAL_RE = re.compile(r"[+-]?[0-9]{1,30}(?:\.[0-9]{1,30})?")
_SYMBOL_RE = re.compile(r"[A-Z0-9]{2,20}USDT")

VALID_ACTIONS = frozenset(
    {
        "OPEN_POSITION",
        "ADD_POSITION",
        "REDUCE_POSITION",
        "CLOSE_POSITION",
        "AMEND_ORDER",
        "CANCEL_ORDER",
        "SET_TP_SL",
        "REPLACE_TP_SL",
    }
)
VALID_SIDES = frozenset({"BUY", "SELL"})
VALID_POSITION_SIDES = frozenset({"BOTH", "LONG", "SHORT"})
VALID_ACCOUNT_MODES = frozenset({"SINGLE_ASSET", "MULTI_ASSET"})
VALID_POSITION_MODES = frozenset({"ONE_WAY", "HEDGE"})
VALID_RISK_DIRECTIONS = frozenset({"INCREASING", "REDUCING"})

RISK_INCREASING_ACTIONS = frozenset({"OPEN_POSITION", "ADD_POSITION"})
RISK_REDUCING_ACTIONS = frozenset(
    {"REDUCE_POSITION", "CLOSE_POSITION", "CANCEL_ORDER", "SET_TP_SL", "REPLACE_TP_SL"}
)


def parse_decimal(value: str | Decimal | int | None, field_name: str = "value") -> Decimal | None:
    """Strictly parse a finite Decimal without float conversion."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid decimal for {field_name}: bool")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        if not _DECIMAL_RE.fullmatch(value):
            raise ValueError(f"Invalid decimal string for {field_name}: {value!r}")
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal for {field_name}") from exc
    else:
        raise ValueError(f"Unsupported numeric type for {field_name}: {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"Non-finite decimal for {field_name}")
    return result


def format_decimal(value: Decimal | None) -> str | None:
    """Render a Decimal in canonical fixed-point form without trailing zeros or exponent."""
    if value is None:
        return None
    if value == ZERO:
        return "0"
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def opposite_side(side: str) -> str:
    if side == "BUY":
        return "SELL"
    if side == "SELL":
        return "BUY"
    raise ValueError(f"Invalid side: {side!r}")


def closing_side_for_position(position_side: str) -> str:
    if position_side == "LONG":
        return "SELL"
    if position_side == "SHORT":
        return "BUY"
    raise ValueError(f"Unsupported position_side for closing: {position_side!r}")


def normalize_price(price: Decimal, tick_size: Decimal, *, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    """Deterministically normalize price to an exact multiple of tick_size."""
    if tick_size <= ZERO:
        raise ValueError("tick_size must be positive")
    with localcontext() as ctx:
        ctx.prec = 64
        steps = (price / tick_size).to_integral_value(rounding=rounding)
        return (steps * tick_size).normalize() if steps != ZERO else ZERO


def normalize_quantity(quantity: Decimal, step_size: Decimal) -> Decimal:
    """Deterministically floor quantity to an exact multiple of step_size (never rounds up)."""
    if step_size <= ZERO:
        raise ValueError("step_size must be positive")
    if quantity <= ZERO:
        return ZERO
    with localcontext() as ctx:
        ctx.prec = 64
        steps = (quantity / step_size).to_integral_value(rounding=ROUND_DOWN)
        return (steps * step_size).normalize() if steps != ZERO else ZERO


@dataclass(frozen=True, slots=True)
class SymbolTradingRulesV1:
    """Normalized USD-M symbol tick/lot/notional rules for deterministic planning."""

    symbol: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal = Decimal("5")
    min_price: Decimal = ZERO
    max_price: Decimal = ZERO
    taker_fee_rate: Decimal = Decimal("0.0005")
    maker_fee_rate: Decimal = Decimal("0.0002")

    def __post_init__(self) -> None:
        if not _SYMBOL_RE.fullmatch(self.symbol):
            raise ValueError(f"Invalid symbol: {self.symbol!r}")
        for attr in ("tick_size", "step_size", "min_qty", "max_qty", "min_notional"):
            val = parse_decimal(getattr(self, attr), attr)
            assert val is not None and val > ZERO, f"{attr} must be positive"
            object.__setattr__(self, attr, val)
        for attr in ("min_price", "max_price", "taker_fee_rate", "maker_fee_rate"):
            val = parse_decimal(getattr(self, attr), attr)
            assert val is not None and val >= ZERO, f"{attr} must be non-negative"
            object.__setattr__(self, attr, val)
        if self.min_qty > self.max_qty:
            raise ValueError("min_qty cannot exceed max_qty")
        if self.max_price > ZERO and self.min_price > self.max_price:
            raise ValueError("min_price cannot exceed max_price")

    @classmethod
    def from_exchange_filters(
        cls,
        symbol: str,
        filters: Mapping[str, Mapping[str, Any]],
        *,
        taker_fee_rate: Decimal = Decimal("0.0005"),
        maker_fee_rate: Decimal = Decimal("0.0002"),
    ) -> SymbolTradingRulesV1:
        price_f = filters["PRICE_FILTER"]
        lot_f = filters["LOT_SIZE"]
        notional_f = filters["MIN_NOTIONAL"]
        tick = parse_decimal(price_f["tickSize"], "tickSize")
        min_price = parse_decimal(price_f.get("minPrice", "0"), "minPrice")
        max_price = parse_decimal(price_f.get("maxPrice", "0"), "maxPrice")
        step = parse_decimal(lot_f["stepSize"], "stepSize")
        min_qty = parse_decimal(lot_f["minQty"], "minQty")
        max_qty = parse_decimal(lot_f["maxQty"], "maxQty")
        min_notional = parse_decimal(notional_f["notional"], "notional")
        assert tick is not None and step is not None and min_qty is not None and max_qty is not None
        assert min_notional is not None and min_price is not None and max_price is not None
        return cls(
            symbol=symbol,
            tick_size=tick,
            step_size=step,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
            min_price=min_price,
            max_price=max_price,
            taker_fee_rate=taker_fee_rate,
            maker_fee_rate=maker_fee_rate,
        )


@dataclass(frozen=True, slots=True)
class PositionContextV1:
    """Optional verified account/position context supplied to the deterministic planner."""

    symbol: str
    position_qty: Decimal = ZERO
    position_side: str | None = None
    entry_price: Decimal | None = None
    mark_price: Decimal | None = None
    account_equity_usdt: Decimal | None = None
    risk_unit_usdt: Decimal | None = None
    account_mode: str = "SINGLE_ASSET"
    position_mode: str = "ONE_WAY"
    existing_protection_order_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _SYMBOL_RE.fullmatch(self.symbol):
            raise ValueError(f"Invalid symbol: {self.symbol!r}")
        qty = parse_decimal(self.position_qty, "position_qty")
        assert qty is not None and qty >= ZERO
        object.__setattr__(self, "position_qty", qty)
        if self.position_side is not None and self.position_side not in ("LONG", "SHORT"):
            raise ValueError(f"Invalid position_side: {self.position_side!r}")
        for attr in ("entry_price", "mark_price", "account_equity_usdt", "risk_unit_usdt"):
            val = parse_decimal(getattr(self, attr), attr)
            if val is not None and val <= ZERO:
                raise ValueError(f"{attr} must be positive when provided")
            object.__setattr__(self, attr, val)
        if self.account_mode not in VALID_ACCOUNT_MODES:
            raise ValueError(f"Unsupported account_mode: {self.account_mode!r}")
        if self.position_mode not in VALID_POSITION_MODES:
            raise ValueError(f"Unsupported position_mode: {self.position_mode!r}")
        if isinstance(self.existing_protection_order_ids, list):
            object.__setattr__(self, "existing_protection_order_ids", tuple(self.existing_protection_order_ids))


@dataclass(frozen=True, slots=True)
class OrderLegV1:
    """Single deterministic order leg within an OrderPlanV1."""

    leg_index: int
    role: str
    symbol: str
    side: str
    position_side: str
    order_type: str
    quantity: Decimal
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    time_in_force: str | None = None
    is_algo: bool = False
    target_order_id: str | None = None
    target_client_order_id: str | None = None
    tp_fraction: Decimal | None = None
    label: str = ""

    def __post_init__(self) -> None:
        qty = parse_decimal(self.quantity, "quantity")
        assert qty is not None and qty >= ZERO
        object.__setattr__(self, "quantity", qty)
        object.__setattr__(self, "price", parse_decimal(self.price, "price"))
        object.__setattr__(self, "stop_price", parse_decimal(self.stop_price, "stop_price"))
        object.__setattr__(self, "tp_fraction", parse_decimal(self.tp_fraction, "tp_fraction"))

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "leg_index": self.leg_index,
            "role": self.role,
            "symbol": self.symbol,
            "side": self.side,
            "position_side": self.position_side,
            "order_type": self.order_type,
            "quantity": format_decimal(self.quantity),
            "price": format_decimal(self.price),
            "stop_price": format_decimal(self.stop_price),
            "reduce_only": self.reduce_only,
            "time_in_force": self.time_in_force,
            "is_algo": self.is_algo,
            "target_order_id": self.target_order_id,
            "target_client_order_id": self.target_client_order_id,
            "tp_fraction": format_decimal(self.tp_fraction),
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> OrderLegV1:
        return cls(
            leg_index=int(payload["leg_index"]),
            role=str(payload["role"]),
            symbol=str(payload["symbol"]),
            side=str(payload["side"]),
            position_side=str(payload["position_side"]),
            order_type=str(payload["order_type"]),
            quantity=parse_decimal(payload["quantity"], "quantity") or ZERO,
            price=parse_decimal(payload.get("price"), "price"),
            stop_price=parse_decimal(payload.get("stop_price"), "stop_price"),
            reduce_only=bool(payload.get("reduce_only", False)),
            time_in_force=payload.get("time_in_force"),
            is_algo=bool(payload.get("is_algo", False)),
            target_order_id=payload.get("target_order_id"),
            target_client_order_id=payload.get("target_client_order_id"),
            tp_fraction=parse_decimal(payload.get("tp_fraction"), "tp_fraction"),
            label=str(payload.get("label", "")),
        )


@dataclass(frozen=True, slots=True)
class OrderPlanValidationV1:
    """Validation summary for an OrderPlanV1."""

    valid: bool
    rejection_reasons: tuple[str, ...]
    risk_direction: str
    estimated_fee: Decimal
    estimated_risk_r: Decimal | None
    account_mode: str
    position_mode: str
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "rejection_reasons": list(self.rejection_reasons),
            "risk_direction": self.risk_direction,
            "estimated_fee": format_decimal(self.estimated_fee),
            "estimated_risk_r": format_decimal(self.estimated_risk_r),
            "account_mode": self.account_mode,
            "position_mode": self.position_mode,
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> OrderPlanValidationV1:
        return cls(
            valid=bool(payload["valid"]),
            rejection_reasons=tuple(payload.get("rejection_reasons", ())),
            risk_direction=str(payload["risk_direction"]),
            estimated_fee=parse_decimal(payload["estimated_fee"], "estimated_fee") or ZERO,
            estimated_risk_r=parse_decimal(payload.get("estimated_risk_r"), "estimated_risk_r"),
            account_mode=str(payload["account_mode"]),
            position_mode=str(payload["position_mode"]),
            warnings=tuple(payload.get("warnings", ())),
        )


def compute_legs_sha256(legs: Sequence[OrderLegV1]) -> str:
    """Deterministic SHA-256 over the ordered canonical leg list."""
    return digest([leg.to_canonical_dict() for leg in legs])


def compute_plan_sha256(
    *,
    intent_id: str,
    revision: int,
    account_scope: str,
    symbol: str,
    action: str,
    legs: Sequence[OrderLegV1],
    risk_direction: str,
    account_mode: str,
    position_mode: str,
) -> str:
    """Deterministic SHA-256 binding intent identity, scope, symbol, action, modes, and legs."""
    payload = {
        "schema": PLAN_SCHEMA,
        "intent_id": intent_id,
        "revision": revision,
        "account_scope": account_scope,
        "symbol": symbol,
        "action": str(action),
        "risk_direction": risk_direction,
        "account_mode": account_mode,
        "position_mode": position_mode,
        "legs": [leg.to_canonical_dict() for leg in legs],
    }
    return digest(payload)


@dataclass(frozen=True, slots=True)
class OrderPlanV1:
    """Deterministic normalized order plan bound to a TradeIntentV1 revision."""

    intent_id: str
    revision: int
    account_scope: str
    symbol: str
    action: str
    legs: tuple[OrderLegV1, ...]
    risk_direction: str
    estimated_fee: Decimal
    estimated_risk_r: Decimal | None
    account_mode: str
    position_mode: str
    plan_sha256: str
    valid: bool
    rejection_reasons: tuple[str, ...]
    validation: OrderPlanValidationV1

    @property
    def legs_sha256(self) -> str:
        return compute_legs_sha256(self.legs)

    def recompute_plan_sha256(self) -> str:
        return compute_plan_sha256(
            intent_id=self.intent_id,
            revision=self.revision,
            account_scope=self.account_scope,
            symbol=self.symbol,
            action=self.action,
            legs=self.legs,
            risk_direction=self.risk_direction,
            account_mode=self.account_mode,
            position_mode=self.position_mode,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PLAN_SCHEMA,
            "intent_id": self.intent_id,
            "revision": self.revision,
            "account_scope": self.account_scope,
            "symbol": self.symbol,
            "action": self.action,
            "legs": [leg.to_canonical_dict() for leg in self.legs],
            "risk_direction": self.risk_direction,
            "estimated_fee": format_decimal(self.estimated_fee),
            "estimated_risk_r": format_decimal(self.estimated_risk_r),
            "account_mode": self.account_mode,
            "position_mode": self.position_mode,
            "plan_sha256": self.plan_sha256,
            "valid": self.valid,
            "rejection_reasons": list(self.rejection_reasons),
            "validation": self.validation.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> OrderPlanV1:
        legs = tuple(OrderLegV1.from_dict(item) for item in payload.get("legs", ()))
        validation = OrderPlanValidationV1.from_dict(payload["validation"])
        return cls(
            intent_id=str(payload["intent_id"]),
            revision=int(payload["revision"]),
            account_scope=str(payload["account_scope"]),
            symbol=str(payload["symbol"]),
            action=str(payload["action"]),
            legs=legs,
            risk_direction=str(payload["risk_direction"]),
            estimated_fee=parse_decimal(payload["estimated_fee"], "estimated_fee") or ZERO,
            estimated_risk_r=parse_decimal(payload.get("estimated_risk_r"), "estimated_risk_r"),
            account_mode=str(payload["account_mode"]),
            position_mode=str(payload["position_mode"]),
            plan_sha256=str(payload["plan_sha256"]),
            valid=bool(payload["valid"]),
            rejection_reasons=tuple(payload.get("rejection_reasons", ())),
            validation=validation,
        )


def _check_price_bounds(price: Decimal, rules: SymbolTradingRulesV1, reasons: list[str], code_prefix: str) -> None:
    if price <= ZERO:
        reasons.append(f"{code_prefix}_NON_POSITIVE")
        return
    if rules.min_price > ZERO and price < rules.min_price:
        reasons.append(f"{code_prefix}_BELOW_MIN_PRICE")
    if rules.max_price > ZERO and price > rules.max_price:
        reasons.append(f"{code_prefix}_ABOVE_MAX_PRICE")


def _check_qty_bounds(qty: Decimal, rules: SymbolTradingRulesV1, reasons: list[str], code_prefix: str) -> None:
    if qty <= ZERO or qty < rules.min_qty:
        reasons.append(f"{code_prefix}_BELOW_MIN_QTY")
    elif qty > rules.max_qty:
        reasons.append(f"{code_prefix}_ABOVE_MAX_QTY")


def _resolve_position_side(position_mode: str, entry_side: str, requested_position_side: str) -> str:
    if position_mode == "ONE_WAY":
        return "BOTH"
    if requested_position_side in ("LONG", "SHORT"):
        return requested_position_side
    return "LONG" if entry_side == "BUY" else "SHORT"


def _build_protective_legs(
    *,
    symbol: str,
    position_direction: str,
    position_side_field: str,
    base_qty: Decimal,
    ref_price: Decimal | None,
    tp_targets: Sequence[Mapping[str, Any]],
    sl_price: Decimal | None,
    rules: SymbolTradingRulesV1,
    start_index: int,
    reasons: list[str],
) -> list[OrderLegV1]:
    """Build normalized TP and SL legs with reduce_only=True and is_algo=True."""
    close_side = closing_side_for_position(position_direction)
    legs: list[OrderLegV1] = []
    next_index = start_index

    if tp_targets:
        explicit_quantities: list[Decimal | None] = []
        fractions: list[Decimal | None] = []
        tp_prices: list[Decimal] = []
        labels: list[str] = []

        for idx, item in enumerate(tp_targets):
            raw_price = parse_decimal(item.get("price"), f"tp_targets[{idx}].price")
            if raw_price is None or raw_price <= ZERO:
                reasons.append(f"TP_{idx + 1}_PRICE_INVALID")
                continue
            norm_tp_price = normalize_price(raw_price, rules.tick_size)
            _check_price_bounds(norm_tp_price, rules, reasons, f"TP_{idx + 1}")
            if ref_price is not None:
                if position_direction == "LONG" and norm_tp_price <= ref_price:
                    reasons.append(f"TP_{idx + 1}_NOT_ABOVE_REFERENCE")
                elif position_direction == "SHORT" and norm_tp_price >= ref_price:
                    reasons.append(f"TP_{idx + 1}_NOT_BELOW_REFERENCE")
            tp_prices.append(norm_tp_price)
            explicit_quantities.append(parse_decimal(item.get("quantity"), f"tp_targets[{idx}].quantity"))
            fractions.append(parse_decimal(item.get("fraction"), f"tp_targets[{idx}].fraction"))
            labels.append(str(item.get("label") or f"TP{idx + 1}"))

        if tp_prices:
            resolved_qtys: list[Decimal] = []
            resolved_fracs: list[Decimal] = []
            count = len(tp_prices)

            if all(q is not None for q in explicit_quantities):
                for q in explicit_quantities:
                    assert q is not None
                    norm_q = normalize_quantity(q, rules.step_size)
                    resolved_qtys.append(norm_q)
                    resolved_fracs.append((norm_q / base_qty) if base_qty > ZERO else ZERO)
                if sum(resolved_qtys, ZERO) > base_qty:
                    reasons.append("TP_TOTAL_QTY_EXCEEDS_POSITION")
            else:
                if any(f is not None for f in fractions):
                    if not all(f is not None and f > ZERO for f in fractions):
                        reasons.append("TP_FRACTIONS_INVALID")
                        norm_fracs = [ONE / Decimal(count)] * count
                    else:
                        norm_fracs = [f for f in fractions if f is not None]
                        if sum(norm_fracs, ZERO) > ONE:
                            reasons.append("TP_FRACTION_SUM_EXCEEDS_ONE")
                else:
                    norm_fracs = [ONE / Decimal(count)] * count

                allocated = ZERO
                for idx, frac in enumerate(norm_fracs):
                    if idx == count - 1 and sum(norm_fracs, ZERO) == ONE:
                        raw_q = max(ZERO, base_qty - allocated)
                    else:
                        raw_q = base_qty * frac
                    norm_q = normalize_quantity(raw_q, rules.step_size)
                    if allocated + norm_q > base_qty:
                        norm_q = normalize_quantity(max(ZERO, base_qty - allocated), rules.step_size)
                    allocated += norm_q
                    resolved_qtys.append(norm_q)
                    resolved_fracs.append(frac)

            for idx, (tp_price, tp_qty, tp_frac, label) in enumerate(
                zip(tp_prices, resolved_qtys, resolved_fracs, labels, strict=True)
            ):
                _check_qty_bounds(tp_qty, rules, reasons, f"TP_{idx + 1}")
                legs.append(
                    OrderLegV1(
                        leg_index=next_index,
                        role="TP",
                        symbol=symbol,
                        side=close_side,
                        position_side=position_side_field,
                        order_type="TAKE_PROFIT_MARKET",
                        quantity=tp_qty,
                        price=None,
                        stop_price=tp_price,
                        reduce_only=True,
                        time_in_force=None,
                        is_algo=True,
                        tp_fraction=tp_frac,
                        label=label,
                    )
                )
                next_index += 1

    if sl_price is not None:
        norm_sl = normalize_price(sl_price, rules.tick_size)
        _check_price_bounds(norm_sl, rules, reasons, "SL")
        if ref_price is not None:
            if position_direction == "LONG" and norm_sl >= ref_price:
                reasons.append("SL_NOT_BELOW_REFERENCE")
            elif position_direction == "SHORT" and norm_sl <= ref_price:
                reasons.append("SL_NOT_ABOVE_REFERENCE")
        sl_qty = normalize_quantity(base_qty, rules.step_size)
        _check_qty_bounds(sl_qty, rules, reasons, "SL")
        legs.append(
            OrderLegV1(
                leg_index=next_index,
                role="SL",
                symbol=symbol,
                side=close_side,
                position_side=position_side_field,
                order_type="STOP_MARKET",
                quantity=sl_qty,
                price=None,
                stop_price=norm_sl,
                reduce_only=True,
                time_in_force=None,
                is_algo=True,
                tp_fraction=ONE,
                label="SL",
            )
        )

    return legs


def size_protective_legs_for_filled_qty(
    planned_legs: Sequence[OrderLegV1],
    filled_qty: Decimal,
    rules: SymbolTradingRulesV1,
) -> tuple[OrderLegV1, ...]:
    """Resize protective TP/SL legs deterministically against actual confirmed position quantity.

    Invariant 7: Protective TP/SL orders size against actual confirmed position quantity
    (handling partial fills cleanly) and never exceed confirmed filled_qty.
    """
    confirmed = normalize_quantity(filled_qty, rules.step_size)
    if confirmed < rules.min_qty:
        return ()

    tp_legs = [leg for leg in planned_legs if leg.role == "TP"]
    sl_legs = [leg for leg in planned_legs if leg.role == "SL"]
    resized: list[OrderLegV1] = []

    if tp_legs:
        total_planned_tp = sum((leg.quantity for leg in tp_legs), ZERO)
        fractions: list[Decimal] = []
        for leg in tp_legs:
            if leg.tp_fraction is not None and leg.tp_fraction > ZERO:
                fractions.append(leg.tp_fraction)
            elif total_planned_tp > ZERO:
                fractions.append(leg.quantity / total_planned_tp)
            else:
                fractions.append(ONE / Decimal(len(tp_legs)))

        frac_sum = sum(fractions, ZERO)
        scale_to_full = frac_sum >= ONE

        remaining = confirmed
        tp_allocs: list[tuple[OrderLegV1, Decimal]] = []
        for idx, (leg, frac) in enumerate(zip(tp_legs, fractions, strict=True)):
            if remaining < rules.min_qty:
                break
            if idx == len(tp_legs) - 1 and scale_to_full:
                qty = normalize_quantity(remaining, rules.step_size)
                if not tp_allocs and qty >= rules.min_qty:
                    tp_allocs.append((tp_legs[0], qty))
                    remaining -= qty
                    continue
            else:
                share = (frac / frac_sum) if frac_sum > ONE else frac
                qty = normalize_quantity(confirmed * share, rules.step_size)
                if qty > remaining:
                    qty = normalize_quantity(remaining, rules.step_size)
            if qty >= rules.min_qty:
                tp_allocs.append((leg, qty))
                remaining -= qty

        # If every individual slice fell below min_qty due to a small partial fill,
        # consolidate onto the primary TP target rather than leaving TP completely dropped.
        if not tp_allocs and confirmed >= rules.min_qty:
            tp_allocs.append((tp_legs[0], confirmed))

        for leg, qty in tp_allocs:
            resized.append(replace(leg, quantity=qty, reduce_only=True, is_algo=True))

    for sl_leg in sl_legs:
        resized.append(replace(sl_leg, quantity=confirmed, reduce_only=True, is_algo=True))

    return tuple(resized)


def plan_trade(
    *,
    intent_id: str,
    revision: int,
    account_scope: str,
    symbol: str,
    action: str,
    side: str,
    order_type: str,
    quantity: str | Decimal,
    rules: SymbolTradingRulesV1,
    price: str | Decimal | None = None,
    tp_targets: Sequence[Mapping[str, Any]] = (),
    sl_price: str | Decimal | None = None,
    position: PositionContextV1 | None = None,
    position_side: str = "BOTH",
    time_in_force: str | None = None,
    target_order_id: str | None = None,
    target_client_order_id: str | None = None,
    existing_protection_order_ids: Sequence[str] = (),
    reduce_only: bool = False,
    reference_price: str | Decimal | None = None,
) -> OrderPlanV1:
    """Build and validate a deterministic OrderPlanV1 with canonical plan_sha256."""
    action_str = str(action)
    reasons: list[str] = []
    warnings: list[str] = []

    if action_str not in VALID_ACTIONS:
        reasons.append("UNSUPPORTED_ACTION")
    if side not in VALID_SIDES:
        reasons.append("INVALID_SIDE")
    if symbol != rules.symbol:
        reasons.append("SYMBOL_RULES_MISMATCH")
    if position is not None and position.symbol != symbol:
        reasons.append("POSITION_CONTEXT_SYMBOL_MISMATCH")

    account_mode = position.account_mode if position is not None else "SINGLE_ASSET"
    position_mode = position.position_mode if position is not None else "ONE_WAY"

    if action_str in RISK_INCREASING_ACTIONS:
        risk_direction = "INCREASING"
    elif action_str in RISK_REDUCING_ACTIONS:
        risk_direction = "REDUCING"
    elif action_str == "AMEND_ORDER":
        risk_direction = "REDUCING" if reduce_only else "INCREASING"
    else:
        risk_direction = "INCREASING"

    raw_qty = parse_decimal(quantity, "quantity") or ZERO
    raw_price = parse_decimal(price, "price")
    raw_sl = parse_decimal(sl_price, "sl_price")
    ref_price = parse_decimal(reference_price, "reference_price")
    if ref_price is None:
        if raw_price is not None and raw_price > ZERO:
            ref_price = normalize_price(raw_price, rules.tick_size)
        elif position is not None and position.mark_price is not None:
            ref_price = normalize_price(position.mark_price, rules.tick_size)
        elif position is not None and position.entry_price is not None:
            ref_price = normalize_price(position.entry_price, rules.tick_size)

    legs: list[OrderLegV1] = []
    estimated_fee = ZERO
    estimated_risk_r: Decimal | None = None

    if action_str in ("OPEN_POSITION", "ADD_POSITION"):
        norm_qty = normalize_quantity(raw_qty, rules.step_size)
        _check_qty_bounds(norm_qty, rules, reasons, "ENTRY")

        norm_price: Decimal | None = None
        tif = time_in_force
        if order_type == "LIMIT":
            if raw_price is None:
                reasons.append("LIMIT_PRICE_REQUIRED")
            else:
                norm_price = normalize_price(raw_price, rules.tick_size)
                _check_price_bounds(norm_price, rules, reasons, "ENTRY")
            if tif is None:
                tif = "GTC"
        elif order_type == "MARKET":
            norm_price = None
            tif = None
        else:
            reasons.append("UNSUPPORTED_ENTRY_ORDER_TYPE")

        eff_ref = norm_price or ref_price
        if eff_ref is not None and norm_qty > ZERO:
            notional = norm_qty * eff_ref
            if notional < rules.min_notional:
                reasons.append("ENTRY_BELOW_MIN_NOTIONAL")
            fee_rate = rules.maker_fee_rate if order_type == "LIMIT" else rules.taker_fee_rate
            estimated_fee = (notional * fee_rate).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
        elif order_type == "MARKET" and eff_ref is None:
            warnings.append("REFERENCE_PRICE_UNAVAILABLE_FOR_NOTIONAL_ESTIMATE")

        pos_dir = "LONG" if side == "BUY" else "SHORT"
        pos_side_field = _resolve_position_side(position_mode, side, position_side)

        if action_str == "ADD_POSITION" and position is not None and position.position_qty > ZERO:
            if position.position_side is not None and position.position_side != pos_dir:
                reasons.append("ADD_SIDE_CONFLICTS_WITH_EXISTING_POSITION")

        legs.append(
            OrderLegV1(
                leg_index=0,
                role="ENTRY" if action_str == "OPEN_POSITION" else "ADD",
                symbol=symbol,
                side=side,
                position_side=pos_side_field,
                order_type=order_type,
                quantity=norm_qty,
                price=norm_price,
                stop_price=None,
                reduce_only=False,
                time_in_force=tif,
                is_algo=False,
                label="ENTRY" if action_str == "OPEN_POSITION" else "ADD",
            )
        )

        # Protective TP/SL legs attached to entry/add
        if tp_targets or raw_sl is not None:
            base_protection_qty = norm_qty
            if action_str == "ADD_POSITION" and position is not None and position.position_qty > ZERO:
                base_protection_qty = normalize_quantity(position.position_qty + norm_qty, rules.step_size)
            prot_legs = _build_protective_legs(
                symbol=symbol,
                position_direction=pos_dir,
                position_side_field=pos_side_field,
                base_qty=base_protection_qty,
                ref_price=eff_ref,
                tp_targets=tp_targets,
                sl_price=raw_sl,
                rules=rules,
                start_index=1,
                reasons=reasons,
            )
            legs.extend(prot_legs)
            if eff_ref is not None and base_protection_qty > ZERO:
                exit_fee = (base_protection_qty * eff_ref * rules.taker_fee_rate).quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
                )
                estimated_fee = (estimated_fee + exit_fee).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
        else:
            warnings.append("NO_STOP_LOSS_SPECIFIED")

        if raw_sl is not None and eff_ref is not None and norm_qty > ZERO:
            norm_sl = normalize_price(raw_sl, rules.tick_size)
            stop_distance = (eff_ref - norm_sl).copy_abs()
            if stop_distance > ZERO:
                stop_risk_usdt = stop_distance * norm_qty + estimated_fee
                risk_unit = None
                if position is not None:
                    if position.risk_unit_usdt is not None:
                        risk_unit = position.risk_unit_usdt
                    elif position.account_equity_usdt is not None:
                        risk_unit = position.account_equity_usdt * DEFAULT_RISK_FRACTION_OF_EQUITY
                if risk_unit is not None and risk_unit > ZERO:
                    estimated_risk_r = (stop_risk_usdt / risk_unit).quantize(
                        Decimal("0.0001"), rounding=ROUND_HALF_EVEN
                    )
                else:
                    estimated_risk_r = ONE

    elif action_str in ("REDUCE_POSITION", "CLOSE_POSITION"):
        # Invariant 6: enforce reduce_only and capped quantity; cannot reverse or enlarge position.
        if position is None or position.position_qty <= ZERO or position.position_side is None:
            reasons.append("NO_OPEN_POSITION_TO_REDUCE" if action_str == "REDUCE_POSITION" else "NO_OPEN_POSITION_TO_CLOSE")
        else:
            required_close_side = closing_side_for_position(position.position_side)
            if side != required_close_side:
                reasons.append("REDUCE_SIDE_WOULD_ENLARGE_POSITION")

            pos_qty_norm = normalize_quantity(position.position_qty, rules.step_size)
            if action_str == "CLOSE_POSITION":
                if raw_qty > pos_qty_norm:
                    warnings.append("CLOSE_QTY_CAPPED_TO_POSITION")
                requested_effective = pos_qty_norm if raw_qty <= ZERO else min(raw_qty, pos_qty_norm)
            else:
                if raw_qty <= ZERO:
                    reasons.append("REDUCE_QTY_MUST_BE_POSITIVE")
                    requested_effective = ZERO
                elif raw_qty > pos_qty_norm:
                    warnings.append("REDUCE_QTY_CAPPED_TO_POSITION")
                    requested_effective = pos_qty_norm
                else:
                    requested_effective = raw_qty

            norm_qty = normalize_quantity(requested_effective, rules.step_size)
            # Never allow normalized qty to exceed position qty
            if norm_qty > pos_qty_norm:
                norm_qty = pos_qty_norm
            _check_qty_bounds(norm_qty, rules, reasons, "REDUCE")

            norm_price = None
            tif = time_in_force
            if order_type == "LIMIT":
                if raw_price is None:
                    reasons.append("LIMIT_PRICE_REQUIRED")
                else:
                    norm_price = normalize_price(raw_price, rules.tick_size)
                    _check_price_bounds(norm_price, rules, reasons, "REDUCE")
                if tif is None:
                    tif = "GTC"
            elif order_type == "MARKET":
                tif = None
            else:
                reasons.append("UNSUPPORTED_REDUCE_ORDER_TYPE")

            eff_ref = norm_price or ref_price
            if eff_ref is not None and norm_qty > ZERO:
                fee_rate = rules.maker_fee_rate if order_type == "LIMIT" else rules.taker_fee_rate
                estimated_fee = (norm_qty * eff_ref * fee_rate).quantize(
                    Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
                )
            estimated_risk_r = ZERO

            pos_side_field = "BOTH" if position_mode == "ONE_WAY" else position.position_side
            legs.append(
                OrderLegV1(
                    leg_index=0,
                    role="CLOSE" if action_str == "CLOSE_POSITION" else "REDUCE",
                    symbol=symbol,
                    side=required_close_side,
                    position_side=pos_side_field,
                    order_type=order_type,
                    quantity=norm_qty,
                    price=norm_price,
                    stop_price=None,
                    reduce_only=True,
                    time_in_force=tif,
                    is_algo=False,
                    label="CLOSE" if action_str == "CLOSE_POSITION" else "REDUCE",
                )
            )

    elif action_str == "AMEND_ORDER":
        if not target_order_id and not target_client_order_id:
            reasons.append("AMEND_TARGET_ORDER_REQUIRED")
        norm_qty = normalize_quantity(raw_qty, rules.step_size)
        _check_qty_bounds(norm_qty, rules, reasons, "AMEND")
        if raw_price is None:
            reasons.append("AMEND_PRICE_REQUIRED")
            norm_price = None
        else:
            norm_price = normalize_price(raw_price, rules.tick_size)
            _check_price_bounds(norm_price, rules, reasons, "AMEND")
            if norm_qty > ZERO and norm_qty * norm_price < rules.min_notional:
                reasons.append("AMEND_BELOW_MIN_NOTIONAL")
            estimated_fee = (norm_qty * norm_price * rules.maker_fee_rate).quantize(
                Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
            )
        pos_side_field = _resolve_position_side(position_mode, side, position_side)
        legs.append(
            OrderLegV1(
                leg_index=0,
                role="AMEND",
                symbol=symbol,
                side=side,
                position_side=pos_side_field,
                order_type="LIMIT",
                quantity=norm_qty,
                price=norm_price,
                stop_price=None,
                reduce_only=bool(reduce_only),
                time_in_force=time_in_force or "GTC",
                is_algo=False,
                target_order_id=target_order_id,
                target_client_order_id=target_client_order_id,
                label="AMEND",
            )
        )
        estimated_risk_r = ZERO if reduce_only else None

    elif action_str == "CANCEL_ORDER":
        if not target_order_id and not target_client_order_id:
            reasons.append("CANCEL_TARGET_ORDER_REQUIRED")
        pos_side_field = _resolve_position_side(position_mode, side, position_side)
        legs.append(
            OrderLegV1(
                leg_index=0,
                role="CANCEL",
                symbol=symbol,
                side=side,
                position_side=pos_side_field,
                order_type="CANCEL",
                quantity=ZERO,
                price=None,
                stop_price=None,
                reduce_only=True,
                time_in_force=None,
                is_algo=False,
                target_order_id=target_order_id,
                target_client_order_id=target_client_order_id,
                label="CANCEL",
            )
        )
        estimated_risk_r = ZERO

    elif action_str in ("SET_TP_SL", "REPLACE_TP_SL"):
        if not tp_targets and raw_sl is None:
            reasons.append("PROTECTION_TARGETS_REQUIRED")

        if position is not None and position.position_qty > ZERO and position.position_side is not None:
            pos_dir = position.position_side
            base_qty = normalize_quantity(position.position_qty, rules.step_size)
            if raw_qty > ZERO and raw_qty < base_qty:
                base_qty = normalize_quantity(raw_qty, rules.step_size)
            elif raw_qty > base_qty:
                warnings.append("PROTECTION_QTY_CAPPED_TO_POSITION")
            pos_side_field = "BOTH" if position_mode == "ONE_WAY" else pos_dir
        else:
            reasons.append("NO_OPEN_POSITION_FOR_PROTECTION")
            pos_dir = "LONG" if side == "BUY" else "SHORT"
            base_qty = ZERO
            pos_side_field = "BOTH"

        if base_qty > ZERO:
            prot_legs = _build_protective_legs(
                symbol=symbol,
                position_direction=pos_dir,
                position_side_field=pos_side_field,
                base_qty=base_qty,
                ref_price=ref_price,
                tp_targets=tp_targets,
                sl_price=raw_sl,
                rules=rules,
                start_index=0,
                reasons=reasons,
            )
            legs.extend(prot_legs)

        if action_str == "REPLACE_TP_SL":
            old_ids = tuple(existing_protection_order_ids) or (
                position.existing_protection_order_ids if position is not None else ()
            )
            if not old_ids:
                warnings.append("NO_EXISTING_PROTECTION_IDS_TO_CANCEL")
            close_side = closing_side_for_position(pos_dir)
            for offset, old_oid in enumerate(old_ids):
                legs.append(
                    OrderLegV1(
                        leg_index=len(legs),
                        role="CANCEL_PROTECTION",
                        symbol=symbol,
                        side=close_side,
                        position_side=pos_side_field,
                        order_type="CANCEL",
                        quantity=ZERO,
                        price=None,
                        stop_price=None,
                        reduce_only=True,
                        time_in_force=None,
                        is_algo=True,
                        target_order_id=old_oid,
                        label=f"CANCEL_OLD_PROT_{offset + 1}",
                    )
                )

        if ref_price is not None and base_qty > ZERO:
            estimated_fee = (base_qty * ref_price * rules.taker_fee_rate).quantize(
                Decimal("0.00000001"), rounding=ROUND_HALF_EVEN
            )
        estimated_risk_r = ZERO

    valid = len(reasons) == 0 and len(legs) > 0
    if not legs and not reasons:
        reasons.append("EMPTY_ORDER_PLAN")
        valid = False

    legs_tuple = tuple(legs)
    rejection_tuple = tuple(reasons)
    warnings_tuple = tuple(warnings)
    plan_sha256 = compute_plan_sha256(
        intent_id=intent_id,
        revision=revision,
        account_scope=account_scope,
        symbol=symbol,
        action=action_str,
        legs=legs_tuple,
        risk_direction=risk_direction,
        account_mode=account_mode,
        position_mode=position_mode,
    )
    validation = OrderPlanValidationV1(
        valid=valid,
        rejection_reasons=rejection_tuple,
        risk_direction=risk_direction,
        estimated_fee=estimated_fee,
        estimated_risk_r=estimated_risk_r,
        account_mode=account_mode,
        position_mode=position_mode,
        warnings=warnings_tuple,
    )
    return OrderPlanV1(
        intent_id=intent_id,
        revision=revision,
        account_scope=account_scope,
        symbol=symbol,
        action=action_str,
        legs=legs_tuple,
        risk_direction=risk_direction,
        estimated_fee=estimated_fee,
        estimated_risk_r=estimated_risk_r,
        account_mode=account_mode,
        position_mode=position_mode,
        plan_sha256=plan_sha256,
        valid=valid,
        rejection_reasons=rejection_tuple,
        validation=validation,
    )
