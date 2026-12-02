"""Deterministic portfolio-aware Fixed-R risk budgeting and position sizing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import re
from typing import Literal

from quant_transport.routes import is_symbol

from .account_context import AccountRiskSnapshotV1, OpenOrdersSnapshotV1, PositionSnapshotV1
from .monitoring_contracts import DECIMAL_PATTERN, utc_milliseconds
from .position_guardian import PositionGuardianPolicy, _position_direction, assess_exchange_protection

SIZING_SCHEMA = "QUANT_POSITION_SIZING_V1"
BATCH_RISK_RESERVATION_SCHEMA = "QUANT_PORTFOLIO_RISK_BATCH_V1"
RiskProfileName = Literal["RESEARCH_SHADOW", "CONSERVATIVE_PILOT", "STANDARD", "OWNER_CEILING"]
RISK_PROFILES: tuple[RiskProfileName, ...] = (
    "RESEARCH_SHADOW",
    "CONSERVATIVE_PILOT",
    "STANDARD",
    "OWNER_CEILING",
)
PILOT_MIN_PER_TRADE_RISK_PCT = Decimal("0.0025")
PILOT_MAX_PER_TRADE_RISK_PCT = Decimal("0.005")
PILOT_MIN_PORTFOLIO_RISK_PCT = Decimal("0.01")
PILOT_MAX_PORTFOLIO_RISK_PCT = Decimal("0.02")
MIN_PER_TRADE_RISK_PCT = Decimal("0.02")
MAX_PER_TRADE_RISK_PCT = Decimal("0.04")
MIN_PORTFOLIO_RISK_PCT = Decimal("0.06")
MAX_PORTFOLIO_RISK_PCT = Decimal("0.10")
DEFAULT_CLUSTER = "CRYPTO_USD_M"
_DECIMAL = re.compile(DECIMAL_PATTERN)
_FRESHNESS = PositionGuardianPolicy()


@dataclass(frozen=True, slots=True)
class _RiskProfileBounds:
    default_per_trade: Decimal
    min_per_trade: Decimal
    max_per_trade: Decimal
    default_portfolio: Decimal
    min_portfolio: Decimal
    max_portfolio: Decimal
    default_cluster: Decimal


RISK_PROFILE_BOUNDS: Mapping[RiskProfileName, _RiskProfileBounds] = {
    "RESEARCH_SHADOW": _RiskProfileBounds(
        default_per_trade=Decimal("0"),
        min_per_trade=Decimal("0"),
        max_per_trade=Decimal("0"),
        default_portfolio=Decimal("0"),
        min_portfolio=Decimal("0"),
        max_portfolio=Decimal("0"),
        default_cluster=Decimal("0"),
    ),
    "CONSERVATIVE_PILOT": _RiskProfileBounds(
        default_per_trade=PILOT_MIN_PER_TRADE_RISK_PCT,
        min_per_trade=PILOT_MIN_PER_TRADE_RISK_PCT,
        max_per_trade=PILOT_MAX_PER_TRADE_RISK_PCT,
        default_portfolio=PILOT_MIN_PORTFOLIO_RISK_PCT,
        min_portfolio=PILOT_MIN_PORTFOLIO_RISK_PCT,
        max_portfolio=PILOT_MAX_PORTFOLIO_RISK_PCT,
        default_cluster=PILOT_MIN_PORTFOLIO_RISK_PCT,
    ),
    "STANDARD": _RiskProfileBounds(
        default_per_trade=MIN_PER_TRADE_RISK_PCT,
        min_per_trade=MIN_PER_TRADE_RISK_PCT,
        max_per_trade=MAX_PER_TRADE_RISK_PCT,
        default_portfolio=MIN_PORTFOLIO_RISK_PCT,
        min_portfolio=MIN_PORTFOLIO_RISK_PCT,
        max_portfolio=MAX_PORTFOLIO_RISK_PCT,
        default_cluster=Decimal("0.04"),
    ),
    "OWNER_CEILING": _RiskProfileBounds(
        default_per_trade=MAX_PER_TRADE_RISK_PCT,
        min_per_trade=MIN_PER_TRADE_RISK_PCT,
        max_per_trade=MAX_PER_TRADE_RISK_PCT,
        default_portfolio=MAX_PORTFOLIO_RISK_PCT,
        min_portfolio=MIN_PORTFOLIO_RISK_PCT,
        max_portfolio=MAX_PORTFOLIO_RISK_PCT,
        default_cluster=Decimal("0.06"),
    ),
}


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
    if not number.is_finite() or abs(number.adjusted()) > 40:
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
    """Owner V2.1 / v1.3 Fixed-R risk profiles, defaults, and hard ceilings."""

    per_trade_risk_pct: Decimal | None = None
    max_portfolio_risk_pct: Decimal | None = None
    correlated_cluster_risk_pct: Decimal | None = None
    fee_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("5")
    max_leverage_cap: Decimal = Decimal("5")
    liquidation_buffer_ratio: Decimal = Decimal("1.5")
    risk_profile: RiskProfileName = "STANDARD"

    @classmethod
    def from_profile(
        cls,
        risk_profile: RiskProfileName,
        *,
        per_trade_risk_pct: Decimal | str | int | None = None,
        max_portfolio_risk_pct: Decimal | str | int | None = None,
        correlated_cluster_risk_pct: Decimal | str | int | None = None,
        fee_bps: Decimal | str | int = Decimal("5"),
        slippage_bps: Decimal | str | int = Decimal("5"),
        max_leverage_cap: Decimal | str | int = Decimal("5"),
        liquidation_buffer_ratio: Decimal | str | int = Decimal("1.5"),
    ) -> OwnerRiskPolicy:
        return cls(
            per_trade_risk_pct=per_trade_risk_pct,
            max_portfolio_risk_pct=max_portfolio_risk_pct,
            correlated_cluster_risk_pct=correlated_cluster_risk_pct,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
            max_leverage_cap=max_leverage_cap,
            liquidation_buffer_ratio=liquidation_buffer_ratio,
            risk_profile=risk_profile,
        )

    def __post_init__(self):
        if type(self.risk_profile) is not str or self.risk_profile not in RISK_PROFILE_BOUNDS:
            raise ValueError("INVALID_RISK_PROFILE")
        bounds = RISK_PROFILE_BOUNDS[self.risk_profile]
        per_trade = bounds.default_per_trade if self.per_trade_risk_pct is None else _dec(self.per_trade_risk_pct)
        max_port = bounds.default_portfolio if self.max_portfolio_risk_pct is None else _dec(self.max_portfolio_risk_pct)
        if self.correlated_cluster_risk_pct is None:
            cluster = min(bounds.default_cluster, max_port)
        else:
            cluster = _dec(self.correlated_cluster_risk_pct)
        fee = _dec(self.fee_bps)
        slip = _dec(self.slippage_bps)
        lev = _dec(self.max_leverage_cap)
        liq_buf = _dec(self.liquidation_buffer_ratio)

        # Global hard ceilings are strictly preserved regardless of profile.
        if per_trade > MAX_PER_TRADE_RISK_PCT:
            raise ValueError("INVALID_PER_TRADE_RISK_PCT")
        if max_port > MAX_PORTFOLIO_RISK_PCT:
            raise ValueError("INVALID_MAX_PORTFOLIO_RISK_PCT")

        if self.risk_profile == "RESEARCH_SHADOW":
            if per_trade != Decimal(0):
                raise ValueError("INVALID_PER_TRADE_RISK_PCT")
            if max_port != Decimal(0):
                raise ValueError("INVALID_MAX_PORTFOLIO_RISK_PCT")
            if cluster != Decimal(0):
                raise ValueError("INVALID_CORRELATED_CLUSTER_RISK_PCT")
        else:
            if per_trade <= 0 or not (bounds.min_per_trade <= per_trade <= bounds.max_per_trade):
                raise ValueError("INVALID_PER_TRADE_RISK_PCT")
            if max_port <= 0 or not (bounds.min_portfolio <= max_port <= bounds.max_portfolio):
                raise ValueError("INVALID_MAX_PORTFOLIO_RISK_PCT")
            if per_trade > max_port:
                raise ValueError("INVALID_PER_TRADE_RISK_PCT")
            if not (Decimal(0) < cluster <= max_port):
                raise ValueError("INVALID_CORRELATED_CLUSTER_RISK_PCT")
        if fee < 0 or fee > Decimal("100") or slip < 0 or slip > Decimal("200"):
            raise ValueError("INVALID_COST_BPS")
        if lev <= 0 or lev > Decimal("20"):
            raise ValueError("INVALID_MAX_LEVERAGE_CAP")
        if liq_buf < Decimal("1") or liq_buf > Decimal("10"):
            raise ValueError("INVALID_LIQUIDATION_BUFFER_RATIO")
        object.__setattr__(self, "per_trade_risk_pct", per_trade)
        object.__setattr__(self, "max_portfolio_risk_pct", max_port)
        object.__setattr__(self, "correlated_cluster_risk_pct", cluster)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "slippage_bps", slip)
        object.__setattr__(self, "max_leverage_cap", lev)
        object.__setattr__(self, "liquidation_buffer_ratio", liq_buf)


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
    risk_profile: RiskProfileName | None = None

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["included_position_symbols"] = list(self.included_position_symbols)
        return data


@dataclass(frozen=True, slots=True)
class RiskReservationRequestV1:
    """One candidate entry in a sequential multi-horizon portfolio risk reservation batch."""

    candidate_id: str
    symbol: str
    direction: str
    entry_price: Decimal | str | None
    stop_price: Decimal | str | None
    instrument: InstrumentConstraints | None
    instrument_leverage: Decimal | str | None
    maintenance_margin_rate: Decimal | str | None
    horizon_lane: str | None = None
    strategy_id: str | None = None

    def __post_init__(self):
        if type(self.candidate_id) is not str or not 1 <= len(self.candidate_id) <= 128:
            raise ValueError("INVALID_RESERVATION_CANDIDATE_ID")
        if self.horizon_lane is not None and (type(self.horizon_lane) is not str or not self.horizon_lane):
            raise ValueError("INVALID_RESERVATION_HORIZON_LANE")
        if self.strategy_id is not None and (type(self.strategy_id) is not str or not self.strategy_id):
            raise ValueError("INVALID_RESERVATION_STRATEGY_ID")


@dataclass(frozen=True, slots=True)
class BatchRiskReservationItemV1:
    candidate_id: str
    horizon_lane: str | None
    strategy_id: str | None
    sizing: PositionSizingV1
    reserved_risk_usdt: str
    reserved_notional_usdt: str
    reserved_margin_usdt: str
    cumulative_portfolio_risk_usdt: str | None
    remaining_portfolio_risk_budget_usdt: str | None
    cumulative_cluster_risk_usdt: str | None
    remaining_cluster_risk_budget_usdt: str | None

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["sizing"] = self.sizing.to_json_object()
        return data


@dataclass(frozen=True, slots=True)
class PortfolioRiskBatchV1:
    risk_profile: RiskProfileName | None
    total_reserved_risk_usdt: str
    total_reserved_notional_usdt: str
    total_reserved_margin_usdt: str
    starting_portfolio_risk_usdt: str | None
    ending_portfolio_risk_usdt: str | None
    remaining_portfolio_risk_budget_usdt: str | None
    items: tuple[BatchRiskReservationItemV1, ...]
    schema: Literal["QUANT_PORTFOLIO_RISK_BATCH_V1"] = BATCH_RISK_RESERVATION_SCHEMA

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["items"] = [item.to_json_object() for item in self.items]
        return data


@dataclass(frozen=True, slots=True)
class _SizingComputation:
    sizing: PositionSizingV1
    reserved_risk: Decimal = Decimal(0)
    reserved_notional: Decimal = Decimal(0)
    reserved_margin: Decimal = Decimal(0)
    base_portfolio_risk: Decimal | None = None
    post_portfolio_risk: Decimal | None = None
    post_remaining_portfolio_budget: Decimal | None = None
    post_cluster_risk: Decimal | None = None
    post_remaining_cluster_budget: Decimal | None = None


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
    risk_profile: RiskProfileName | None = None,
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
        risk_profile=risk_profile,
    )


def _size_position_with_reservations(
    *,
    account: AccountRiskSnapshotV1 | None,
    positions: Sequence[PositionSnapshotV1] | None,
    symbol: str,
    direction: str,
    entry_price: Decimal | str | None,
    stop_price: Decimal | str | None,
    instrument: InstrumentConstraints | None,
    policy: OwnerRiskPolicy | None = None,
    open_orders: OpenOrdersSnapshotV1 | None = None,
    now_ms: int | None = None,
    instrument_leverage: Decimal | str | None = None,
    maintenance_margin_rate: Decimal | str | None = None,
    cluster_map: Mapping[str, str] | None = None,
    prior_reserved_portfolio_risk: Decimal = Decimal(0),
    prior_reserved_cluster_risk: Decimal = Decimal(0),
    prior_reserved_gross_notional: Decimal = Decimal(0),
    prior_reserved_margin_usdt: Decimal = Decimal(0),
) -> _SizingComputation:
    if not isinstance(policy, OwnerRiskPolicy):
        return _SizingComputation(
            _unavailable("INVALID_RISK_POLICY", symbol=symbol if isinstance(symbol, str) else None)
        )
    profile = policy.risk_profile
    if not is_symbol(symbol) or direction not in ("LONG", "SHORT"):
        return _SizingComputation(
            _unavailable("INVALID_ORDER_PARAMS", symbol=symbol if isinstance(symbol, str) else None, risk_profile=profile)
        )
    if not isinstance(account, AccountRiskSnapshotV1):
        return _SizingComputation(
            _unavailable("ACCOUNT_SNAPSHOT_MISSING", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if account.freshness == "UNAVAILABLE_LOCKED":
        return _SizingComputation(
            _unavailable("ACCOUNT_UNAVAILABLE_LOCKED", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if type(now_ms) is not int or not 0 < now_ms <= 253_402_300_799_999:
        return _SizingComputation(
            _unavailable("EVALUATION_CLOCK_REQUIRED", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if (account.freshness != "FRESH"
            or not 0 <= now_ms - utc_milliseconds(account.captured_utc) <= _FRESHNESS.max_account_age_ms):
        return _SizingComputation(
            _unavailable("ACCOUNT_STALE", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if positions is None:
        return _SizingComputation(
            _unavailable("POSITIONS_SNAPSHOT_MISSING", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if not isinstance(positions, Sequence) or not all(type(row) is PositionSnapshotV1 for row in positions):
        return _SizingComputation(
            _unavailable("POSITIONS_SNAPSHOT_INVALID", symbol=symbol, direction=direction, risk_profile=profile)
        )
    identities = {(pos.symbol, pos.side) for pos in positions}
    if len(identities) != len(positions):
        return _SizingComputation(
            _unavailable("POSITIONS_SNAPSHOT_DUPLICATE", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if any((sym, "BOTH") in identities for sym, side in identities if side != "BOTH"):
        return _SizingComputation(
            _unavailable("POSITIONS_SNAPSHOT_SIDE_CONFLICT", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if len(positions) != account.open_position_count:
        return _SizingComputation(
            _unavailable("POSITIONS_SNAPSHOT_INCOMPLETE", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if not isinstance(instrument, InstrumentConstraints):
        return _SizingComputation(
            _unavailable("INVALID_INSTRUMENT_CONSTRAINTS", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if entry_price is None or stop_price is None:
        return _SizingComputation(
            _unavailable("MISSING_ENTRY_OR_STOP", symbol=symbol, direction=direction, risk_profile=profile)
        )

    if type(open_orders) is not OpenOrdersSnapshotV1:
        return _SizingComputation(
            _unavailable("OPEN_ORDERS_SNAPSHOT_REQUIRED", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if open_orders.has_duplicate_orders():
        return _SizingComputation(
            _unavailable("OPEN_ORDERS_DUPLICATE", symbol=symbol, direction=direction, risk_profile=profile)
        )
    source_statuses = open_orders.source_statuses(now_ms, _FRESHNESS.max_open_orders_age_ms)
    if source_statuses != ("OK", "OK"):
        reason = "OPEN_ORDERS_STALE" if "STALE" in source_statuses else "OPEN_ORDERS_INCOMPLETE"
        return _SizingComputation(
            _unavailable(reason, symbol=symbol, direction=direction, risk_profile=profile)
        )
    try:
        leverage = _dec(instrument_leverage)
        mmr = _dec(maintenance_margin_rate)
        if not Decimal(1) <= leverage <= Decimal(125) or not 0 < mmr < Decimal("0.25"):
            raise ValueError("INVALID_LEVERAGE_OR_MAINTENANCE_MARGIN")
    except (ValueError, InvalidOperation):
        return _SizingComputation(
            _unavailable("LEVERAGE_OR_MAINTENANCE_MARGIN_REQUIRED", symbol=symbol, direction=direction, risk_profile=profile)
        )

    try:
        equity = _dec(account.total_equity_usdt)
        available_margin = _dec(account.available_margin_usdt)
        account_gross = _dec(account.gross_exposure_usdt)
        entry = _dec(entry_price)
        stop = _dec(stop_price)
    except (ValueError, InvalidOperation):
        return _SizingComputation(
            _unavailable("INVALID_NUMERIC_INPUT", symbol=symbol, direction=direction, risk_profile=profile)
        )

    if equity <= 0 or available_margin <= 0:
        return _SizingComputation(
            _unavailable("INSUFFICIENT_EQUITY_OR_MARGIN", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if entry <= 0 or stop <= 0:
        return _SizingComputation(
            _unavailable("INVALID_STOP_OR_ENTRY", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if (direction == "LONG" and not stop < entry) or (direction == "SHORT" and not stop > entry):
        return _SizingComputation(
            _unavailable("INVALID_STOP_SIDE", symbol=symbol, direction=direction, risk_profile=profile)
        )
    with localcontext() as ctx:
        ctx.prec = 128
        aligned = stop % instrument.tick_size == 0
    if not aligned:
        return _SizingComputation(
            _unavailable("STOP_OFF_TICK_GRID", symbol=symbol, direction=direction, risk_profile=profile)
        )
    if abs(entry - stop) < instrument.tick_size:
        return _SizingComputation(
            _unavailable("STOP_WITHIN_ONE_TICK", symbol=symbol, direction=direction, risk_profile=profile)
        )

    clusters = cluster_map or {}
    target_cluster = clusters.get(symbol, DEFAULT_CLUSTER)
    included_symbols = tuple(sorted({pos.symbol for pos in positions}))

    with localcontext() as ctx:
        ctx.prec = 128
        base_portfolio_risk = Decimal(0)
        base_cluster_risk = Decimal(0)
        notionals = [Decimal(pos.notional_usdt) for pos in positions]
        if (sum(amount.copy_abs() for amount in notionals) != account_gross
                or sum(notionals) != Decimal(account.net_exposure_usdt)):
            return _SizingComputation(
                _unavailable("POSITIONS_EXPOSURE_MISMATCH", symbol=symbol, direction=direction, risk_profile=profile)
            )

        one_side_rate = (policy.fee_bps + policy.slippage_bps) / Decimal(10_000)
        for pos in positions:
            protection, orders = assess_exchange_protection(pos, open_orders, source_statuses=source_statuses)
            if protection != "EXCHANGE_PROTECTED":
                return _SizingComputation(
                    _unavailable(protection, symbol=symbol, direction=direction, risk_profile=profile)
                )
            pos_direction = _position_direction(pos)
            levels = [Decimal(order.stop_price) for order in orders]
            mark = Decimal(pos.mark_price)
            if any(level >= mark if pos_direction == "LONG" else level <= mark for level in levels):
                return _SizingComputation(
                    _unavailable("PROTECTIVE_STOP_BREACHED", symbol=symbol, direction=direction, risk_profile=profile)
                )
            worst = min(levels) if pos_direction == "LONG" else max(levels)
            pos_risk = Decimal(pos.position_qty).copy_abs() * (abs(mark - worst) + worst * one_side_rate)
            base_portfolio_risk += pos_risk
            pos_cluster = clusters.get(pos.symbol, DEFAULT_CLUSTER)
            if pos_cluster == target_cluster and pos_direction == direction:
                base_cluster_risk += pos_risk

        existing_portfolio_risk = base_portfolio_risk + prior_reserved_portfolio_risk
        existing_cluster_risk = base_cluster_risk + prior_reserved_cluster_risk
        current_gross = account_gross + prior_reserved_gross_notional
        effective_available_margin = max(Decimal(0), available_margin - prior_reserved_margin_usdt)

        per_trade_budget = equity * policy.per_trade_risk_pct
        max_portfolio_budget = equity * policy.max_portfolio_risk_pct
        remaining_portfolio_budget = max(Decimal(0), max_portfolio_budget - existing_portfolio_risk)
        max_cluster_budget = equity * policy.correlated_cluster_risk_pct
        correlated_cluster_budget = max(Decimal(0), max_cluster_budget - existing_cluster_risk)
        effective_risk_budget = min(per_trade_budget, remaining_portfolio_budget, correlated_cluster_budget)

        def fail_with_budgets(code: str) -> _SizingComputation:
            return _SizingComputation(
                _unavailable(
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
                    risk_profile=profile,
                ),
                base_portfolio_risk=base_portfolio_risk,
                post_portfolio_risk=existing_portfolio_risk,
                post_remaining_portfolio_budget=remaining_portfolio_budget,
                post_cluster_risk=existing_cluster_risk,
                post_remaining_cluster_budget=correlated_cluster_budget,
            )

        if profile == "RESEARCH_SHADOW":
            return fail_with_budgets("RESEARCH_SHADOW_ZERO_EXPOSURE")

        if effective_risk_budget <= 0:
            code = (
                "PORTFOLIO_RISK_BUDGET_EXHAUSTED"
                if remaining_portfolio_budget <= 0
                else "CLUSTER_RISK_BUDGET_EXHAUSTED"
            )
            return fail_with_budgets(code)

        if effective_available_margin <= 0:
            return fail_with_budgets("AVAILABLE_MARGIN_EXHAUSTED")

        stop_distance = abs(entry - stop)
        unit_risk_usdt = stop_distance + (entry + stop) * one_side_rate
        qty_by_risk = effective_risk_budget / unit_risk_usdt

        # Portfolio leverage ceiling
        max_notional_by_leverage = max(Decimal(0), equity * policy.max_leverage_cap - current_gross)
        qty_by_leverage = max_notional_by_leverage / entry

        # Use explicit venue leverage for initial margin and reserve entry costs.
        margin_factor = (Decimal(1) / leverage) + one_side_rate
        max_notional_by_margin = effective_available_margin / margin_factor
        qty_by_margin = max_notional_by_margin / entry

        # Local deterministic margin buffer estimate, not an exchange liquidation price.
        stop_pct = stop_distance / entry
        liq_cushion = min(equity, effective_available_margin)
        required_equity_fraction = stop_pct * policy.liquidation_buffer_ratio + mmr
        if Decimal(1) / leverage < required_equity_fraction:
            return _SizingComputation(
                _unavailable(
                    "ESTIMATED_LIQUIDATION_BUFFER_INSUFFICIENT",
                    symbol=symbol,
                    direction=direction,
                    risk_profile=profile,
                ),
                base_portfolio_risk=base_portfolio_risk,
                post_portfolio_risk=existing_portfolio_risk,
                post_remaining_portfolio_budget=remaining_portfolio_budget,
                post_cluster_risk=existing_cluster_risk,
                post_remaining_cluster_budget=correlated_cluster_budget,
            )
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
            return fail_with_budgets(f"{binding}_EXHAUSTED")

        # Deterministic floor to exchange step_size (never round up risk).
        steps = (constrained_qty / instrument.step_size).to_integral_value(rounding=ROUND_FLOOR)
        rounded_qty = steps * instrument.step_size
        if rounded_qty < instrument.min_qty:
            return fail_with_budgets("BELOW_MIN_QTY")

        notional = rounded_qty * entry
        if notional < instrument.min_notional:
            return fail_with_budgets("BELOW_MIN_NOTIONAL")

        actual_risk = rounded_qty * unit_risk_usdt
        est_margin = notional / leverage
        reserved_margin = notional * margin_factor
        post_leverage = (current_gross + notional) / equity
        post_portfolio_risk = existing_portfolio_risk + actual_risk
        post_remaining_portfolio_budget = max(Decimal(0), max_portfolio_budget - post_portfolio_risk)
        post_cluster_risk = existing_cluster_risk + actual_risk
        post_remaining_cluster_budget = max(Decimal(0), max_cluster_budget - post_cluster_risk)

        return _SizingComputation(
            sizing=PositionSizingV1(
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
                risk_profile=profile,
            ),
            reserved_risk=actual_risk,
            reserved_notional=notional,
            reserved_margin=reserved_margin,
            base_portfolio_risk=base_portfolio_risk,
            post_portfolio_risk=post_portfolio_risk,
            post_remaining_portfolio_budget=post_remaining_portfolio_budget,
            post_cluster_risk=post_cluster_risk,
            post_remaining_cluster_budget=post_remaining_cluster_budget,
        )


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
    open_orders: OpenOrdersSnapshotV1 | None = None,
    now_ms: int | None = None,
    instrument_leverage: Decimal | str | None = None,
    maintenance_margin_rate: Decimal | str | None = None,
    cluster_map: Mapping[str, str] | None = None,
) -> PositionSizingV1:
    """Compute deterministic Fixed-R quantity across the full portfolio (R01).

    Fails closed returning SIZING_UNAVAILABLE whenever account snapshot is
    UNAVAILABLE_LOCKED, STALE, or required inputs are missing or invalid.
    """
    return _size_position_with_reservations(
        account=account,
        positions=positions,
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        stop_price=stop_price,
        instrument=instrument,
        policy=policy,
        open_orders=open_orders,
        now_ms=now_ms,
        instrument_leverage=instrument_leverage,
        maintenance_margin_rate=maintenance_margin_rate,
        cluster_map=cluster_map,
    ).sizing


def reserve_portfolio_risk_batch(
    requests: Sequence[RiskReservationRequestV1],
    *,
    account: AccountRiskSnapshotV1 | None,
    positions: Sequence[PositionSnapshotV1] | None,
    policy: OwnerRiskPolicy | None = None,
    open_orders: OpenOrdersSnapshotV1 | None = None,
    now_ms: int | None = None,
    cluster_map: Mapping[str, str] | None = None,
) -> PortfolioRiskBatchV1:
    """Sequentially size and reserve risk budget across concurrent multi-horizon candidates.

    Each accepted candidate deducts its actual risk, cluster risk, gross notional, and
    required margin from the remaining portfolio capacity before subsequent candidates
    are evaluated, preventing concurrent same-symbol or correlated candidates from
    double-spending the same remaining risk budget.
    """
    if not isinstance(requests, Sequence) or isinstance(requests, (str, bytes)):
        raise ValueError("INVALID_RISK_BATCH_REQUESTS")
    if any(type(req) is not RiskReservationRequestV1 for req in requests):
        raise ValueError("INVALID_RISK_BATCH_REQUESTS")
    seen_ids: set[str] = set()
    for req in requests:
        if req.candidate_id in seen_ids:
            raise ValueError("DUPLICATE_RESERVATION_CANDIDATE_ID")
        seen_ids.add(req.candidate_id)

    clusters = cluster_map or {}
    reserved_portfolio_risk = Decimal(0)
    reserved_cluster_risk: dict[tuple[str, str], Decimal] = {}
    reserved_gross_notional = Decimal(0)
    reserved_margin_usdt = Decimal(0)

    starting_portfolio_risk: Decimal | None = None
    ending_portfolio_risk: Decimal | None = None
    remaining_portfolio_budget: Decimal | None = None
    items: list[BatchRiskReservationItemV1] = []

    with localcontext() as ctx:
        ctx.prec = 128
        for req in requests:
            target_cluster = clusters.get(req.symbol, DEFAULT_CLUSTER) if is_symbol(req.symbol) else DEFAULT_CLUSTER
            cluster_key = (target_cluster, req.direction)
            prior_cluster = reserved_cluster_risk.get(cluster_key, Decimal(0))

            comp = _size_position_with_reservations(
                account=account,
                positions=positions,
                symbol=req.symbol,
                direction=req.direction,
                entry_price=req.entry_price,
                stop_price=req.stop_price,
                instrument=req.instrument,
                policy=policy,
                open_orders=open_orders,
                now_ms=now_ms,
                instrument_leverage=req.instrument_leverage,
                maintenance_margin_rate=req.maintenance_margin_rate,
                cluster_map=cluster_map,
                prior_reserved_portfolio_risk=reserved_portfolio_risk,
                prior_reserved_cluster_risk=prior_cluster,
                prior_reserved_gross_notional=reserved_gross_notional,
                prior_reserved_margin_usdt=reserved_margin_usdt,
            )

            if starting_portfolio_risk is None and comp.base_portfolio_risk is not None:
                starting_portfolio_risk = comp.base_portfolio_risk
            if comp.post_portfolio_risk is not None:
                ending_portfolio_risk = comp.post_portfolio_risk
            if comp.post_remaining_portfolio_budget is not None:
                remaining_portfolio_budget = comp.post_remaining_portfolio_budget

            if comp.sizing.status == "OK":
                reserved_portfolio_risk += comp.reserved_risk
                reserved_cluster_risk[cluster_key] = prior_cluster + comp.reserved_risk
                reserved_gross_notional += comp.reserved_notional
                reserved_margin_usdt += comp.reserved_margin

            items.append(
                BatchRiskReservationItemV1(
                    candidate_id=req.candidate_id,
                    horizon_lane=req.horizon_lane,
                    strategy_id=req.strategy_id,
                    sizing=comp.sizing,
                    reserved_risk_usdt=_text(comp.reserved_risk),
                    reserved_notional_usdt=_text(comp.reserved_notional),
                    reserved_margin_usdt=_text(comp.reserved_margin),
                    cumulative_portfolio_risk_usdt=(
                        _text(comp.post_portfolio_risk) if comp.post_portfolio_risk is not None else None
                    ),
                    remaining_portfolio_risk_budget_usdt=(
                        _text(comp.post_remaining_portfolio_budget)
                        if comp.post_remaining_portfolio_budget is not None
                        else None
                    ),
                    cumulative_cluster_risk_usdt=(
                        _text(comp.post_cluster_risk) if comp.post_cluster_risk is not None else None
                    ),
                    remaining_cluster_risk_budget_usdt=(
                        _text(comp.post_remaining_cluster_budget)
                        if comp.post_remaining_cluster_budget is not None
                        else None
                    ),
                )
            )

    return PortfolioRiskBatchV1(
        risk_profile=policy.risk_profile if isinstance(policy, OwnerRiskPolicy) else None,
        total_reserved_risk_usdt=_text(reserved_portfolio_risk),
        total_reserved_notional_usdt=_text(reserved_gross_notional),
        total_reserved_margin_usdt=_text(reserved_margin_usdt),
        starting_portfolio_risk_usdt=_text(starting_portfolio_risk) if starting_portfolio_risk is not None else None,
        ending_portfolio_risk_usdt=_text(ending_portfolio_risk) if ending_portfolio_risk is not None else None,
        remaining_portfolio_risk_budget_usdt=(
            _text(remaining_portfolio_budget) if remaining_portfolio_budget is not None else None
        ),
        items=tuple(items),
    )
