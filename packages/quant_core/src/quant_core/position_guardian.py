"""REST-backed advisory Position Guardian (R01 full-portfolio, R02 normal+algo open orders)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import re
from typing import Literal

from quant_transport.routes import SYMBOLS, is_symbol

from .account_context import (
    AccountRiskSnapshotV1, OpenOrderSnapshotV1, OpenOrdersSnapshotV1, PositionSnapshotV1,
)
from .model import digest
from .monitoring_contracts import DECIMAL_PATTERN, utc_milliseconds, utc_timestamp

GUARDIAN_ALERT_SCHEMA = "QUANT_POSITION_GUARDIAN_ALERT_V1"
GUARDIAN_REPORT_SCHEMA = "QUANT_POSITION_GUARDIAN_REPORT_V1"
DELIVERY_LABEL_NO_LLM = "DETERMINISTIC_ALERT_NO_LLM"
GUARDIAN_DISCLAIMER = (
    "ADVISORY_ONLY: Position Guardian is read-only and advisory; it never executes, "
    "modifies, or replaces exchange protective orders."
)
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
        raise ValueError("GUARDIAN_DECIMAL_INVALID")
    if isinstance(value, Decimal):
        number = value
    elif type(value) is int:
        number = Decimal(value)
    elif type(value) is str and _DECIMAL.fullmatch(value) is not None:
        number = Decimal(value)
    else:
        raise ValueError("GUARDIAN_DECIMAL_INVALID")
    if not number.is_finite():
        raise ValueError("GUARDIAN_DECIMAL_INVALID")
    return number


def _text(number: Decimal, quant: Decimal = Decimal("0.000001")) -> str:
    val = number.quantize(quant, rounding=ROUND_HALF_EVEN)
    if val == 0:
        return "0"
    rendered = format(val, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


@dataclass(frozen=True, slots=True)
class PositionGuardianPolicy:
    stop_proximity_pct: Decimal = Decimal("0.015")
    liquidation_proximity_pct: Decimal = Decimal("0.05")
    stop_mismatch_tolerance_pct: Decimal = Decimal("0.005")
    max_quote_age_ms: int = 60_000
    max_account_age_ms: int = 300_000
    max_open_orders_age_ms: int = 120_000
    max_structural_context_age_ms: int = 1_800_000

    def __post_init__(self):
        stop_p = _dec(self.stop_proximity_pct)
        liq_p = _dec(self.liquidation_proximity_pct)
        mis_p = _dec(self.stop_mismatch_tolerance_pct)
        if not (Decimal(0) < stop_p < Decimal(1) and Decimal(0) < liq_p < Decimal(1)
                and Decimal(0) <= mis_p < Decimal(1)):
            raise ValueError("INVALID_GUARDIAN_POLICY")
        for ms in (self.max_quote_age_ms, self.max_account_age_ms,
                   self.max_open_orders_age_ms, self.max_structural_context_age_ms):
            if type(ms) is not int or ms <= 0:
                raise ValueError("INVALID_GUARDIAN_POLICY")
        object.__setattr__(self, "stop_proximity_pct", stop_p)
        object.__setattr__(self, "liquidation_proximity_pct", liq_p)
        object.__setattr__(self, "stop_mismatch_tolerance_pct", mis_p)


@dataclass(frozen=True, slots=True)
class GuardianQuote:
    symbol: str
    mark_price: str
    observed_utc: str
    bid_price: str | None = None
    ask_price: str | None = None

    def __post_init__(self):
        if not is_symbol(self.symbol):
            raise ValueError("INVALID_GUARDIAN_QUOTE")
        if _dec(self.mark_price) <= 0:
            raise ValueError("INVALID_GUARDIAN_QUOTE")
        if self.bid_price is not None and _dec(self.bid_price) <= 0:
            raise ValueError("INVALID_GUARDIAN_QUOTE")
        if self.ask_price is not None and _dec(self.ask_price) <= 0:
            raise ValueError("INVALID_GUARDIAN_QUOTE")
        utc_milliseconds(self.observed_utc)


@dataclass(frozen=True, slots=True)
class ManualTradePlan:
    symbol: str
    direction: Literal["LONG", "SHORT"]
    stop_price: str | None = None
    invalidation_level: str | None = None
    notes: str | None = None

    def __post_init__(self):
        if not is_symbol(self.symbol) or self.direction not in ("LONG", "SHORT"):
            raise ValueError("INVALID_MANUAL_TRADE_PLAN")
        if self.stop_price is not None and _dec(self.stop_price) <= 0:
            raise ValueError("INVALID_MANUAL_TRADE_PLAN")
        if self.invalidation_level is not None and _dec(self.invalidation_level) <= 0:
            raise ValueError("INVALID_MANUAL_TRADE_PLAN")


@dataclass(frozen=True, slots=True)
class CachedStructuralContext:
    symbol: str
    as_of_utc: str
    regime_1d_4h: str | None = None
    invalidation_level: str | None = None
    source_card_id: str | None = None

    def __post_init__(self):
        if not is_symbol(self.symbol):
            raise ValueError("INVALID_CACHED_STRUCTURAL_CONTEXT")
        utc_milliseconds(self.as_of_utc)
        if self.invalidation_level is not None and _dec(self.invalidation_level) <= 0:
            raise ValueError("INVALID_CACHED_STRUCTURAL_CONTEXT")


@dataclass(frozen=True, slots=True)
class GuardianAlertV1:
    alert_id: str
    symbol: str | None
    is_off_universe: bool
    alert_type: Literal[
        "STOP_LOSS_PROXIMITY",
        "LIQUIDATION_PROXIMITY",
        "STRUCTURAL_INVALIDATION",
        "MISSING_PROTECTIVE_STOP",
        "PROTECTION_MISMATCH",
        "PROTECTION_UNKNOWN",
        "VENUE_HALT_OR_STALE_DATA",
    ]
    severity: Literal["CRITICAL", "HIGH", "WARNING"]
    protection_status: Literal["EXCHANGE_PROTECTED", "UNPROTECTED_OBSERVED", "PROTECTION_UNKNOWN", "UNKNOWN"]
    delivery_label: Literal["DETERMINISTIC_ALERT_NO_LLM"]
    bypass_llm: bool
    mark_price: str | None
    liquidation_price: str | None
    exchange_observed_stops: tuple[str, ...]
    exchange_observed_order_categories: tuple[str, ...]
    manual_plan_stop: str | None
    reason_codes: tuple[str, ...]
    message: str
    advisory_only_disclaimer: str
    generated_utc: str
    schema: Literal["QUANT_POSITION_GUARDIAN_ALERT_V1"] = GUARDIAN_ALERT_SCHEMA

    def __post_init__(self):
        if self.schema != GUARDIAN_ALERT_SCHEMA:
            raise ValueError("INVALID_GUARDIAN_ALERT_SCHEMA")
        if self.delivery_label != DELIVERY_LABEL_NO_LLM or self.bypass_llm is not True:
            raise ValueError("GUARDIAN_MUST_BYPASS_LLM")
        if self.symbol is not None and not is_symbol(self.symbol):
            raise ValueError("INVALID_GUARDIAN_ALERT_SYMBOL")
        if type(self.is_off_universe) is not bool:
            raise ValueError("INVALID_GUARDIAN_ALERT_FLAGS")
        utc_milliseconds(self.generated_utc)

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["exchange_observed_stops"] = list(self.exchange_observed_stops)
        data["exchange_observed_order_categories"] = list(self.exchange_observed_order_categories)
        data["reason_codes"] = list(self.reason_codes)
        return data


@dataclass(frozen=True, slots=True)
class PositionStatusV1:
    symbol: str
    direction: Literal["LONG", "SHORT"]
    is_off_universe: bool
    position_qty: str
    mark_price: str
    liquidation_price: str | None
    protection_status: Literal["EXCHANGE_PROTECTED", "UNPROTECTED_OBSERVED", "PROTECTION_UNKNOWN"]
    exchange_observed_stops: tuple[str, ...]
    exchange_observed_order_ids: tuple[str, ...]
    exchange_observed_categories: tuple[str, ...]
    manual_plan_stop: str | None
    distance_to_stop_pct: str | None
    distance_to_liquidation_pct: str | None
    structural_context_reused: bool
    observation_notes: tuple[str, ...]

    def to_json_object(self) -> dict:
        data = asdict(self)
        for key in ("exchange_observed_stops", "exchange_observed_order_ids",
                    "exchange_observed_categories", "observation_notes"):
            data[key] = list(data[key])
        return data


@dataclass(frozen=True, slots=True)
class GuardianReportV1:
    checked_utc: str
    delivery_label: Literal["DETERMINISTIC_ALERT_NO_LLM"]
    bypass_llm: bool
    full_scan_required: bool
    account_freshness: str
    normal_orders_status: str
    algo_orders_status: str
    evaluated_positions: tuple[PositionStatusV1, ...]
    alerts: tuple[GuardianAlertV1, ...]
    advisory_only_disclaimer: str = GUARDIAN_DISCLAIMER
    schema: Literal["QUANT_POSITION_GUARDIAN_REPORT_V1"] = GUARDIAN_REPORT_SCHEMA

    def to_json_object(self) -> dict:
        return {
            "schema": self.schema,
            "checked_utc": self.checked_utc,
            "delivery_label": self.delivery_label,
            "bypass_llm": self.bypass_llm,
            "full_scan_required": self.full_scan_required,
            "account_freshness": self.account_freshness,
            "normal_orders_status": self.normal_orders_status,
            "algo_orders_status": self.algo_orders_status,
            "evaluated_positions": [row.to_json_object() for row in self.evaluated_positions],
            "alerts": [row.to_json_object() for row in self.alerts],
            "advisory_only_disclaimer": self.advisory_only_disclaimer,
        }


def _position_direction(position: PositionSnapshotV1) -> Literal["LONG", "SHORT"]:
    if position.side in ("LONG", "SHORT"):
        return position.side
    return "LONG" if Decimal(position.position_qty) > 0 else "SHORT"


def _make_alert(
    *,
    symbol: str | None,
    is_off_universe: bool,
    alert_type: str,
    severity: str,
    protection_status: str,
    mark_price: str | None,
    liquidation_price: str | None,
    exchange_observed_stops: tuple[str, ...],
    exchange_observed_order_categories: tuple[str, ...],
    manual_plan_stop: str | None,
    reason_codes: tuple[str, ...],
    message: str,
    generated_utc: str,
) -> GuardianAlertV1:
    alert_id = digest([
        GUARDIAN_ALERT_SCHEMA, symbol, alert_type, severity, protection_status,
        mark_price, liquidation_price, list(exchange_observed_stops), manual_plan_stop,
        list(reason_codes), generated_utc,
    ])
    return GuardianAlertV1(
        alert_id=alert_id,
        symbol=symbol,
        is_off_universe=is_off_universe,
        alert_type=alert_type,
        severity=severity,
        protection_status=protection_status,
        delivery_label=DELIVERY_LABEL_NO_LLM,
        bypass_llm=True,
        mark_price=mark_price,
        liquidation_price=liquidation_price,
        exchange_observed_stops=exchange_observed_stops,
        exchange_observed_order_categories=exchange_observed_order_categories,
        manual_plan_stop=manual_plan_stop,
        reason_codes=reason_codes,
        message=message,
        advisory_only_disclaimer=GUARDIAN_DISCLAIMER,
        generated_utc=generated_utc,
    )


def _matching_exchange_protective_orders(
    position: PositionSnapshotV1,
    direction: Literal["LONG", "SHORT"],
    open_orders: OpenOrdersSnapshotV1 | None,
    *,
    normal_fresh: bool,
    algo_fresh: bool,
) -> tuple[OpenOrderSnapshotV1, ...]:
    if open_orders is None:
        return ()
    expected_side = "SELL" if direction == "LONG" else "BUY"
    matched = []
    for order in open_orders.orders:
        if order.category == "NORMAL" and not normal_fresh:
            continue
        if order.category == "ALGO" and not algo_fresh:
            continue
        if (order.symbol == position.symbol
                and order.side == expected_side
                and order.reduce_only
                and order.status in _ACTIVE_ORDER_STATUSES
                and order.order_type in _PROTECTIVE_STOP_TYPES
                and order.stop_price is not None):
            matched.append(order)
    return tuple(matched)


def _effective_adverse_distance_pct(direction: str, mark: Decimal, level: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 64
        if direction == "LONG":
            return (mark - level) / mark
        return (level - mark) / mark


def _regime_opposes_direction(direction: str, regime_1d_4h: str | None) -> bool:
    if not regime_1d_4h or "|" not in regime_1d_4h:
        return False
    _, h4 = regime_1d_4h.split("|", 1)
    state4 = h4.removeprefix("4H_")
    return (direction == "LONG" and state4 == "DOWN") or (direction == "SHORT" and state4 == "UP")


class PositionGuardian:
    """Lightweight REST position monitor reusing cached structural context (no 5-TF scan)."""

    def __init__(self, *, policy: PositionGuardianPolicy = PositionGuardianPolicy(),
                 universe_symbols: Sequence[str] = SYMBOLS):
        self.policy = policy
        self.universe_symbols = frozenset(universe_symbols)

    def evaluate(
        self,
        *,
        now_ms: int,
        account: AccountRiskSnapshotV1 | None,
        positions: Sequence[PositionSnapshotV1],
        open_orders: OpenOrdersSnapshotV1 | None = None,
        quotes: Mapping[str, GuardianQuote] | None = None,
        manual_plans: Mapping[str, ManualTradePlan] | None = None,
        cached_structural_context: Mapping[str, CachedStructuralContext] | None = None,
        venue_halted: bool = False,
        venue_halt_reason: str | None = None,
    ) -> GuardianReportV1:
        checked_utc = utc_timestamp(now_ms)
        quotes_map = quotes or {}
        plans_map = manual_plans or {}
        struct_map = cached_structural_context or {}
        alerts: list[GuardianAlertV1] = []
        statuses: list[PositionStatusV1] = []

        # Venue halt / account snapshot freshness check
        account_freshness = account.freshness if isinstance(account, AccountRiskSnapshotV1) else "UNAVAILABLE_LOCKED"
        account_stale = False
        if account_freshness == "FRESH" and account.captured_utc is not None:
            age_ms = now_ms - utc_milliseconds(account.captured_utc)
            if age_ms < 0 or age_ms > self.policy.max_account_age_ms:
                account_stale = True
                account_freshness = "STALE"

        if venue_halted or account_freshness != "FRESH":
            reasons = []
            if venue_halted:
                reasons.append(venue_halt_reason or "VENUE_HALTED")
            if account_freshness != "FRESH":
                reasons.append(f"ACCOUNT_{account_freshness}")
            alerts.append(_make_alert(
                symbol=None,
                is_off_universe=False,
                alert_type="VENUE_HALT_OR_STALE_DATA",
                severity="CRITICAL",
                protection_status="UNKNOWN",
                mark_price=None,
                liquidation_price=None,
                exchange_observed_stops=(),
                exchange_observed_order_categories=(),
                manual_plan_stop=None,
                reason_codes=tuple(reasons),
                message=f"Position Guardian data warning ({', '.join(reasons)}); manual exchange check required.",
                generated_utc=checked_utc,
            ))

        # Open-order source observability (NORMAL + ALGO)
        if open_orders is None:
            normal_status = "UNAVAILABLE"
            algo_status = "UNAVAILABLE"
        else:
            normal_status = open_orders.normal_orders_status
            algo_status = open_orders.algo_orders_status
            if open_orders.captured_utc is None:
                if normal_status == "OK":
                    normal_status = "UNAVAILABLE"
                if algo_status == "OK":
                    algo_status = "UNAVAILABLE"
            else:
                orders_age = now_ms - utc_milliseconds(open_orders.captured_utc)
                if orders_age < 0 or orders_age > self.policy.max_open_orders_age_ms:
                    if normal_status == "OK":
                        normal_status = "STALE"
                    if algo_status == "OK":
                        algo_status = "STALE"

        normal_fresh = normal_status == "OK"
        algo_fresh = algo_status == "OK"
        both_order_sources_complete = normal_fresh and algo_fresh

        # Evaluate ALL nonzero positions including off-universe symbols (R01).
        for pos in positions:
            if Decimal(pos.position_qty) == 0:
                continue
            direction = _position_direction(pos)
            is_off_universe = pos.symbol not in self.universe_symbols
            notes: list[str] = []
            if is_off_universe:
                notes.append("OFF_UNIVERSE_POSITION")

            quote = quotes_map.get(pos.symbol)
            mark_str = pos.mark_price
            if quote is not None:
                q_age = now_ms - utc_milliseconds(quote.observed_utc)
                if 0 <= q_age <= self.policy.max_quote_age_ms:
                    mark_str = quote.mark_price
                else:
                    notes.append("QUOTE_STALE")
                    alerts.append(_make_alert(
                        symbol=pos.symbol,
                        is_off_universe=is_off_universe,
                        alert_type="VENUE_HALT_OR_STALE_DATA",
                        severity="HIGH",
                        protection_status="UNKNOWN",
                        mark_price=pos.mark_price,
                        liquidation_price=pos.liquidation_price,
                        exchange_observed_stops=(),
                        exchange_observed_order_categories=(),
                        manual_plan_stop=plans_map[pos.symbol].stop_price if pos.symbol in plans_map else None,
                        reason_codes=("QUOTE_STALE",),
                        message=f"{pos.symbol} lightweight quote is stale; fell back to account snapshot mark.",
                        generated_utc=checked_utc,
                    ))

            mark = Decimal(mark_str)
            manual_plan = plans_map.get(pos.symbol)
            manual_stop_str = manual_plan.stop_price if manual_plan and manual_plan.direction == direction else None

            matched_orders = _matching_exchange_protective_orders(
                pos, direction, open_orders, normal_fresh=normal_fresh, algo_fresh=algo_fresh,
            )
            exchange_stops = tuple(sorted({order.stop_price for order in matched_orders if order.stop_price is not None}))
            exchange_order_ids = tuple(order.order_id for order in matched_orders)
            exchange_categories = tuple(sorted({order.category for order in matched_orders}))

            # Truthfulness Invariant (Roadmap V2.1):
            # Missing/stale/unavailable/unsupported open-order data NEVER proves
            # protection AND NEVER proves absence of protection -> PROTECTION_UNKNOWN.
            if matched_orders:
                protection_status: Literal["EXCHANGE_PROTECTED", "UNPROTECTED_OBSERVED", "PROTECTION_UNKNOWN"] = (
                    "EXCHANGE_PROTECTED"
                )
                if not both_order_sources_complete:
                    notes.append(f"PARTIAL_ORDER_VISIBILITY:NORMAL={normal_status},ALGO={algo_status}")
            elif both_order_sources_complete:
                protection_status = "UNPROTECTED_OBSERVED"
                notes.append("NO_EXCHANGE_PROTECTIVE_STOP_OBSERVED")
                if manual_stop_str is not None:
                    notes.append("MANUAL_PLAN_ONLY_NOT_ON_EXCHANGE")
                alerts.append(_make_alert(
                    symbol=pos.symbol,
                    is_off_universe=is_off_universe,
                    alert_type="MISSING_PROTECTIVE_STOP",
                    severity="CRITICAL",
                    protection_status=protection_status,
                    mark_price=mark_str,
                    liquidation_price=pos.liquidation_price,
                    exchange_observed_stops=(),
                    exchange_observed_order_categories=(),
                    manual_plan_stop=manual_stop_str,
                    reason_codes=tuple(notes),
                    message=(
                        f"{pos.symbol} ({direction}) has no observed exchange protective stop in NORMAL or ALGO open orders."
                        + (f" Manual plan stop {manual_stop_str} is not observed on exchange." if manual_stop_str else "")
                    ),
                    generated_utc=checked_utc,
                ))
            else:
                protection_status = "PROTECTION_UNKNOWN"
                unknown_reasons = []
                if normal_status != "OK":
                    unknown_reasons.append(f"NORMAL_ORDERS_{normal_status}")
                if algo_status != "OK":
                    unknown_reasons.append(f"ALGO_ORDERS_{algo_status}")
                notes.extend(unknown_reasons)
                alerts.append(_make_alert(
                    symbol=pos.symbol,
                    is_off_universe=is_off_universe,
                    alert_type="PROTECTION_UNKNOWN",
                    severity="WARNING",
                    protection_status=protection_status,
                    mark_price=mark_str,
                    liquidation_price=pos.liquidation_price,
                    exchange_observed_stops=(),
                    exchange_observed_order_categories=(),
                    manual_plan_stop=manual_stop_str,
                    reason_codes=tuple(unknown_reasons),
                    message=(
                        f"{pos.symbol} ({direction}) protective-order status is PROTECTION_UNKNOWN "
                        f"(NORMAL={normal_status}, ALGO={algo_status}); verify protection directly on venue."
                    ),
                    generated_utc=checked_utc,
                ))

            # Check exchange-observed vs manual-plan protective stop mismatch & qty coverage
            if matched_orders:
                pos_qty = abs(Decimal(pos.position_qty))
                has_close_all = any(Decimal(o.orig_qty) == 0 and o.reduce_only for o in matched_orders)
                covered_qty = sum(Decimal(o.orig_qty) for o in matched_orders)
                mismatch_reasons: list[str] = []
                if not has_close_all and covered_qty < pos_qty:
                    mismatch_reasons.append("PROTECTIVE_QTY_UNDERCOVERED")
                if manual_stop_str is not None:
                    manual_stop_dec = Decimal(manual_stop_str)
                    with localcontext() as ctx:
                        ctx.prec = 64
                        closest_diff = min(
                            abs(Decimal(ex_stop) - manual_stop_dec) / manual_stop_dec
                            for ex_stop in exchange_stops
                        )
                    if closest_diff > self.policy.stop_mismatch_tolerance_pct:
                        mismatch_reasons.append("EXCHANGE_MANUAL_STOP_MISMATCH")
                if mismatch_reasons:
                    notes.extend(mismatch_reasons)
                    alerts.append(_make_alert(
                        symbol=pos.symbol,
                        is_off_universe=is_off_universe,
                        alert_type="PROTECTION_MISMATCH",
                        severity="HIGH",
                        protection_status=protection_status,
                        mark_price=mark_str,
                        liquidation_price=pos.liquidation_price,
                        exchange_observed_stops=exchange_stops,
                        exchange_observed_order_categories=exchange_categories,
                        manual_plan_stop=manual_stop_str,
                        reason_codes=tuple(mismatch_reasons),
                        message=(
                            f"{pos.symbol} ({direction}) exchange protective order(s) {list(exchange_stops)} "
                            f"differ from manual plan stop {manual_stop_str} or position quantity."
                        ),
                        generated_utc=checked_utc,
                    ))

            # Stop-loss proximity warning (prefer exchange-observed stop; fall back to manual plan stop)
            reference_stop = None
            stop_source = None
            if exchange_stops:
                stop_decs = [Decimal(s) for s in exchange_stops]
                reference_stop = max(stop_decs) if direction == "LONG" else min(stop_decs)
                stop_source = "EXCHANGE_OBSERVED_STOP"
            elif manual_stop_str is not None:
                reference_stop = Decimal(manual_stop_str)
                stop_source = "MANUAL_PLAN_STOP"

            dist_stop_str = None
            if reference_stop is not None:
                dist_stop = _effective_adverse_distance_pct(direction, mark, reference_stop)
                dist_stop_str = _text(dist_stop)
                if dist_stop <= self.policy.stop_proximity_pct:
                    severity = "CRITICAL" if dist_stop <= Decimal(0) else "HIGH"
                    reason = "STOP_LEVEL_BREACHED" if dist_stop <= Decimal(0) else "STOP_PROXIMITY_THRESHOLD"
                    alerts.append(_make_alert(
                        symbol=pos.symbol,
                        is_off_universe=is_off_universe,
                        alert_type="STOP_LOSS_PROXIMITY",
                        severity=severity,
                        protection_status=protection_status,
                        mark_price=mark_str,
                        liquidation_price=pos.liquidation_price,
                        exchange_observed_stops=exchange_stops,
                        exchange_observed_order_categories=exchange_categories,
                        manual_plan_stop=manual_stop_str,
                        reason_codes=(reason, stop_source),
                        message=(
                            f"{pos.symbol} ({direction}) mark {mark_str} is within {_text(dist_stop * 100)}% of "
                            f"{stop_source} {_text(reference_stop)}."
                        ),
                        generated_utc=checked_utc,
                    ))

            # Liquidation-price proximity warning
            dist_liq_str = None
            if pos.liquidation_price is not None:
                liq = Decimal(pos.liquidation_price)
                dist_liq = _effective_adverse_distance_pct(direction, mark, liq)
                dist_liq_str = _text(dist_liq)
                if dist_liq <= self.policy.liquidation_proximity_pct:
                    alerts.append(_make_alert(
                        symbol=pos.symbol,
                        is_off_universe=is_off_universe,
                        alert_type="LIQUIDATION_PROXIMITY",
                        severity="CRITICAL",
                        protection_status=protection_status,
                        mark_price=mark_str,
                        liquidation_price=pos.liquidation_price,
                        exchange_observed_stops=exchange_stops,
                        exchange_observed_order_categories=exchange_categories,
                        manual_plan_stop=manual_stop_str,
                        reason_codes=("LIQUIDATION_PROXIMITY_THRESHOLD",),
                        message=(
                            f"{pos.symbol} ({direction}) mark {mark_str} is within {_text(dist_liq * 100)}% "
                            f"of liquidation price {pos.liquidation_price}."
                        ),
                        generated_utc=checked_utc,
                    ))

            # Structural / plan invalidation alert (reusing valid cached structural context; no 5-TF scan!)
            struct = struct_map.get(pos.symbol)
            structural_reused = False
            invalidation_reasons: list[str] = []
            if struct is not None:
                s_age = now_ms - utc_milliseconds(struct.as_of_utc)
                if 0 <= s_age <= self.policy.max_structural_context_age_ms:
                    structural_reused = True
                    if _regime_opposes_direction(direction, struct.regime_1d_4h):
                        invalidation_reasons.append("CACHED_4H_REGIME_OPPOSED")
                    if struct.invalidation_level is not None:
                        inv = Decimal(struct.invalidation_level)
                        if (direction == "LONG" and mark <= inv) or (direction == "SHORT" and mark >= inv):
                            invalidation_reasons.append("CACHED_STRUCTURAL_LEVEL_BREACHED")
            if manual_plan is not None and manual_plan.direction == direction and manual_plan.invalidation_level is not None:
                plan_inv = Decimal(manual_plan.invalidation_level)
                if (direction == "LONG" and mark <= plan_inv) or (direction == "SHORT" and mark >= plan_inv):
                    invalidation_reasons.append("MANUAL_PLAN_INVALIDATION_BREACHED")

            if invalidation_reasons:
                alerts.append(_make_alert(
                    symbol=pos.symbol,
                    is_off_universe=is_off_universe,
                    alert_type="STRUCTURAL_INVALIDATION",
                    severity="HIGH",
                    protection_status=protection_status,
                    mark_price=mark_str,
                    liquidation_price=pos.liquidation_price,
                    exchange_observed_stops=exchange_stops,
                    exchange_observed_order_categories=exchange_categories,
                    manual_plan_stop=manual_stop_str,
                    reason_codes=tuple(invalidation_reasons),
                    message=f"{pos.symbol} ({direction}) triggered invalidation ({', '.join(invalidation_reasons)}).",
                    generated_utc=checked_utc,
                ))

            statuses.append(PositionStatusV1(
                symbol=pos.symbol,
                direction=direction,
                is_off_universe=is_off_universe,
                position_qty=pos.position_qty,
                mark_price=mark_str,
                liquidation_price=pos.liquidation_price,
                protection_status=protection_status,
                exchange_observed_stops=exchange_stops,
                exchange_observed_order_ids=exchange_order_ids,
                exchange_observed_categories=exchange_categories,
                manual_plan_stop=manual_stop_str,
                distance_to_stop_pct=dist_stop_str,
                distance_to_liquidation_pct=dist_liq_str,
                structural_context_reused=structural_reused,
                observation_notes=tuple(notes),
            ))

        return GuardianReportV1(
            checked_utc=checked_utc,
            delivery_label=DELIVERY_LABEL_NO_LLM,
            bypass_llm=True,
            full_scan_required=False,
            account_freshness=account_freshness,
            normal_orders_status=normal_status,
            algo_orders_status=algo_status,
            evaluated_positions=tuple(statuses),
            alerts=tuple(alerts),
        )
