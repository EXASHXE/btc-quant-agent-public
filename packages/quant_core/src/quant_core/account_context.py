"""Normalize and cache secret-free USD-M account aggregates for Layer 2."""

import hmac
import json
import re
from dataclasses import asdict, dataclass, replace
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from hashlib import sha256

from quant_transport.clock import TIMING_MODEL, Sample, check_elapsed
from quant_transport.layer2 import (
    ACCOUNT,
    BALANCE,
    OPEN_ALGO_ORDERS,
    OPEN_ORDERS,
    POSITION_RISK,
    AccountCapture,
    Layer2Approval,
    Layer2Transport,
)
from quant_transport.layer2_store import ACCOUNT_CAPTURE, Layer2Store
from quant_transport.routes import SourceBlocked, is_symbol, require

from .model import encode
from .monitoring_contracts import (
    ACCOUNT_SCHEMA,
    AccountContextV1,
    utc_milliseconds,
    utc_timestamp,
    validate_account_context_v1,
)

MAX_ROWS = 2048
MAX_SNAPSHOT_BYTES = 1024 * 1024
RISK_SCHEMA = "QUANT_ACCOUNT_RISK_SNAPSHOT_V1"
SINGLE_ASSET = "SINGLE_ASSET"
_MONEY = re.compile(r"-?[0-9]{1,24}(?:\.[0-9]{1,18})?")
_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ORDER_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,47}")
ORDER_CATEGORIES = ("NORMAL", "ALGO")
ORDER_SIDES = ("BUY", "SELL")
ORDER_SOURCE_STATUSES = ("OK", "UNQUERIED", "UNSUPPORTED", "UNAVAILABLE", "STALE")


def _amount(value, *, nonnegative=False):
    require(type(value) is str and _MONEY.fullmatch(value) is not None, "LAYER2_DECIMAL_INVALID")
    number = Decimal(value)
    require(not nonnegative or number >= 0, "LAYER2_DECIMAL_RANGE")
    return number


def _text(number):
    if not number:
        return "0"
    value = format(number, "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def _rows(value):
    require(type(value) is list and len(value) <= MAX_ROWS and all(type(row) is dict for row in value),
            "LAYER2_RESPONSE_ROWS")
    return value


@dataclass(frozen=True, slots=True)
class PositionExposureV1:
    symbol: str
    gross_exposure_usdt: str
    net_exposure_usdt: str

    def __post_init__(self):
        gross = _amount(self.gross_exposure_usdt, nonnegative=True)
        net = _amount(self.net_exposure_usdt)
        require(is_symbol(self.symbol) and net.copy_abs() <= gross, "LAYER2_POSITION_SUMMARY_INVALID")


@dataclass(frozen=True, slots=True)
class AccountRiskSnapshotV1:
    schema: str
    captured_utc: str | None
    freshness: str
    margin_mode: str
    total_equity_usdt: str | None
    available_margin_usdt: str | None
    initial_margin_usdt: str | None
    gross_exposure_usdt: str | None
    net_exposure_usdt: str | None
    effective_leverage: str | None
    open_position_count: int | None

    def __post_init__(self):
        require(self.schema == RISK_SCHEMA and self.margin_mode == SINGLE_ASSET, "LAYER2_RISK_FIELDS")
        amounts = (self.total_equity_usdt, self.available_margin_usdt, self.initial_margin_usdt,
                   self.gross_exposure_usdt, self.net_exposure_usdt, self.effective_leverage)
        if self.freshness == "UNAVAILABLE_LOCKED":
            require(self.captured_utc is None and self.open_position_count is None
                    and all(value is None for value in amounts), "LAYER2_RISK_FIELDS")
            return
        require(self.freshness in ("FRESH", "STALE") and type(self.open_position_count) is int
                and 0 <= self.open_position_count <= MAX_ROWS, "LAYER2_RISK_FIELDS")
        validate_account_context_v1(AccountContextV1(
            ACCOUNT_SCHEMA, self.freshness, self.captured_utc, self.gross_exposure_usdt, self.net_exposure_usdt,
            self.effective_leverage, self.initial_margin_usdt, self.available_margin_usdt,
        ).to_json_object())
        equity = _amount(self.total_equity_usdt, nonnegative=True)
        gross = _amount(self.gross_exposure_usdt, nonnegative=True)
        require((gross == 0) == (self.open_position_count == 0)
                and (gross == 0 or equity > 0)
                and _amount(self.effective_leverage) == _leverage(gross, equity), "LAYER2_RISK_TOTALS")


LOCKED_RISK = AccountRiskSnapshotV1(
    RISK_SCHEMA, None, "UNAVAILABLE_LOCKED", SINGLE_ASSET, None, None, None, None, None, None, None,
)


@dataclass(frozen=True, slots=True)
class PositionSnapshotV1:
    symbol: str
    side: str
    position_qty: str
    entry_price: str
    mark_price: str
    notional_usdt: str
    unrealized_pnl_usdt: str
    margin_mode: str
    liquidation_price: str | None = None

    def __post_init__(self):
        require(is_symbol(self.symbol) and self.side in ("BOTH", "LONG", "SHORT")
                and self.margin_mode == SINGLE_ASSET, "LAYER2_POSITION_FIELDS")
        quantity = _amount(self.position_qty)
        notional = _amount(self.notional_usdt)
        require(quantity != 0 and (quantity > 0) == (notional > 0) and notional != 0
                and (self.side == "BOTH" or (self.side == "LONG") == (quantity > 0)), "LAYER2_POSITION_SIGN")
        require(_amount(self.entry_price) > 0 and _amount(self.mark_price) > 0, "LAYER2_POSITION_PRICE")
        _amount(self.unrealized_pnl_usdt)
        if self.liquidation_price is not None:
            require(_amount(self.liquidation_price) > 0, "LAYER2_POSITION_PRICE")


def _validate_contract(data, cls):
    from dataclasses import fields

    keys = {field.name for field in fields(cls)}
    require(type(data) is dict and (data.keys() == keys or
            (cls is PositionSnapshotV1 and data.keys() == keys - {"liquidation_price"})), "LAYER2_SNAPSHOT_FIELDS")
    return cls(**data)


def validate_account_risk_snapshot_v1(data):
    return _validate_contract(data, AccountRiskSnapshotV1)


def validate_position_snapshot_v1(data):
    return _validate_contract(data, PositionSnapshotV1)


@dataclass(frozen=True, slots=True)
class OpenOrderSnapshotV1:
    order_id: str
    symbol: str
    side: str
    order_type: str
    category: str
    reduce_only: bool
    price: str | None
    stop_price: str | None
    orig_qty: str
    status: str
    updated_utc: str
    position_side: str
    executed_qty: str
    remaining_qty: str
    close_position: bool

    def __post_init__(self):
        require(
            type(self.order_id) is str and _ORDER_ID.fullmatch(self.order_id) is not None
            and is_symbol(self.symbol)
            and self.side in ORDER_SIDES
            and type(self.order_type) is str and _ORDER_CODE.fullmatch(self.order_type) is not None
            and self.category in ORDER_CATEGORIES
            and self.position_side in ("BOTH", "LONG", "SHORT")
            and type(self.close_position) is bool
            and type(self.reduce_only) is bool
            and type(self.status) is str and _ORDER_CODE.fullmatch(self.status) is not None,
            "LAYER2_OPEN_ORDER_FIELDS",
        )
        if self.price is not None:
            require(_amount(self.price) > 0, "LAYER2_OPEN_ORDER_PRICE")
        if self.stop_price is not None:
            require(_amount(self.stop_price) > 0, "LAYER2_OPEN_ORDER_PRICE")
        qty = _amount(self.orig_qty, nonnegative=True)
        executed = _amount(self.executed_qty, nonnegative=True)
        remaining = _amount(self.remaining_qty, nonnegative=True)
        with localcontext() as ctx:
            ctx.prec = 80
            require(executed + remaining == qty and (qty > 0 or self.close_position),
                    "LAYER2_OPEN_ORDER_QTY")
        try:
            utc_milliseconds(self.updated_utc)
        except ValueError:
            require(False, "LAYER2_OPEN_ORDER_CLOCK")

    def to_json_object(self) -> dict:
        return asdict(self)


def validate_open_order_snapshot_v1(data) -> OpenOrderSnapshotV1:
    return _validate_contract(data, OpenOrderSnapshotV1)


@dataclass(frozen=True, slots=True)
class OpenOrdersSnapshotV1:
    captured_utc: str | None
    normal_orders_status: str
    algo_orders_status: str
    orders: tuple[OpenOrderSnapshotV1, ...] = ()

    def __post_init__(self):
        require(
            self.normal_orders_status in ORDER_SOURCE_STATUSES
            and self.algo_orders_status in ORDER_SOURCE_STATUSES
            and type(self.orders) is tuple
            and all(type(row) is OpenOrderSnapshotV1 for row in self.orders),
            "LAYER2_OPEN_ORDERS_FIELDS",
        )
        if self.captured_utc is not None:
            try:
                utc_milliseconds(self.captured_utc)
            except ValueError:
                require(False, "LAYER2_OPEN_ORDERS_CLOCK")

    def source_statuses(self, now_ms: int, max_age_ms: int) -> tuple[str, str]:
        statuses = (self.normal_orders_status, self.algo_orders_status)
        if self.captured_utc is None:
            return tuple("UNAVAILABLE" if status == "OK" else status for status in statuses)
        if not 0 <= now_ms - utc_milliseconds(self.captured_utc) <= max_age_ms:
            return tuple("STALE" if status == "OK" else status for status in statuses)
        return statuses

    def has_duplicate_orders(self) -> bool:
        return len({(order.category, order.order_id) for order in self.orders}) != len(self.orders)

    def to_json_object(self) -> dict:
        return {
            "captured_utc": self.captured_utc,
            "normal_orders_status": self.normal_orders_status,
            "algo_orders_status": self.algo_orders_status,
            "orders": [row.to_json_object() for row in self.orders],
        }


def _optional_positive_price(raw):
    if raw is None:
        return None
    if type(raw) is int:
        raw = str(raw)
    number = _amount(raw, nonnegative=True)
    return None if number == 0 else _text(number)


def _normalize_order_id(raw) -> str:
    if type(raw) is int and raw > 0:
        return str(raw)
    require(type(raw) is str and _ORDER_ID.fullmatch(raw) is not None, "LAYER2_OPEN_ORDER_ID")
    return raw


def _normalize_order_rows(payload, category: str, default_ms: int) -> list[OpenOrderSnapshotV1]:
    if type(payload) is dict:
        for key in ("orders", "openOrders", "data"):
            if key in payload and type(payload[key]) is list:
                payload = payload[key]
                break
    rows = _rows(payload)
    normalized = []
    seen = set()
    for row in rows:
        raw_id = row.get("algoId") if category == "ALGO" and "algoId" in row else row.get("orderId")
        order_id = _normalize_order_id(raw_id)
        require((category, order_id) not in seen, "LAYER2_OPEN_ORDER_DUPLICATE")
        seen.add((category, order_id))
        symbol = row.get("symbol")
        side = row.get("side")
        order_type = (
            row.get("orderType") or row.get("algoType") or row.get("type")
            if category == "ALGO" else row.get("type")
        )
        reduce_only = row.get("reduceOnly", False)
        close_position = row.get("closePosition", False)
        if "reduceOnly" in row and type(row["reduceOnly"]) is not bool:
            require(False, "LAYER2_OPEN_ORDER_FIELDS")
        if "closePosition" in row and type(row["closePosition"]) is not bool:
            require(False, "LAYER2_OPEN_ORDER_FIELDS")
        price = _optional_positive_price(row.get("price"))
        raw_stop = row.get("triggerPrice") if category == "ALGO" and "triggerPrice" in row else row.get("stopPrice")
        stop_price = _optional_positive_price(raw_stop)
        raw_qty = row.get("quantity") if category == "ALGO" and "quantity" in row else row.get("origQty")
        if type(raw_qty) is int:
            raw_qty = str(raw_qty)
        if raw_qty is None and close_position is True:
            raw_qty = "0"
        orig_qty = _amount(raw_qty, nonnegative=True)
        # Conditional ALGO orders in NEW state have not executed. NORMAL orders
        # and any partially filled orders require explicit execution quantity.
        status = row.get("algoStatus") if category == "ALGO" and "algoStatus" in row else row.get("status")
        raw_executed = row.get("executedQty", row.get("actualQty"))
        if raw_executed is None and (close_position is True or (category == "ALGO" and status == "NEW")):
            raw_executed = "0"
        if type(raw_executed) is int:
            raw_executed = str(raw_executed)
        executed_qty = _amount(raw_executed, nonnegative=True)
        with localcontext() as ctx:
            ctx.prec = 80
            remaining_qty = orig_qty - executed_qty
        raw_time = row.get("updateTime") or row.get("createTime") or row.get("time") or default_ms
        require(type(raw_time) is int and 0 < raw_time <= 253_402_300_799_999, "LAYER2_OPEN_ORDER_CLOCK")
        normalized.append(OpenOrderSnapshotV1(
            order_id=order_id,
            symbol=symbol,
            side=side,
            order_type=order_type,
            category=category,
            reduce_only=reduce_only,
            price=price,
            stop_price=stop_price,
            orig_qty=_text(orig_qty),
            position_side=row.get("positionSide"),
            executed_qty=_text(executed_qty),
            remaining_qty=_text(remaining_qty),
            close_position=close_position,
            status=status,
            updated_utc=utc_timestamp(raw_time),
        ))
    return normalized


def normalize_open_orders_capture(capture: AccountCapture) -> OpenOrdersSnapshotV1:
    """Normalize secret-free NORMAL and ALGO open orders without fabricating absent sources."""
    normal_status = capture.route_status(OPEN_ORDERS)
    algo_status = capture.route_status(OPEN_ALGO_ORDERS)
    orders: list[OpenOrderSnapshotV1] = []
    if normal_status == "OK":
        orders.extend(_normalize_order_rows(capture._read_json(OPEN_ORDERS), "NORMAL", capture.captured_ms))
    if algo_status == "OK":
        orders.extend(_normalize_order_rows(capture._read_json(OPEN_ALGO_ORDERS), "ALGO", capture.captured_ms))
    orders.sort(key=lambda row: (row.symbol, row.category, row.order_id))
    return OpenOrdersSnapshotV1(
        captured_utc=utc_timestamp(capture.captured_ms),
        normal_orders_status=normal_status,
        algo_orders_status=algo_status,
        orders=tuple(orders),
    )


def fetch_open_orders(policy, store, *, clock=None, boot=None, include_algo_orders: bool = True,
                      allow_algo_unsupported: bool = True) -> OpenOrdersSnapshotV1:
    """Execute a lightweight GET-only open-order capture (normal + optional algo)."""
    transport = Layer2Transport(policy, store, clock=clock, boot=boot)
    with transport.capture_open_orders(include_algo_orders=include_algo_orders,
                                       allow_algo_unsupported=allow_algo_unsupported) as capture:
        try:
            return normalize_open_orders_capture(capture)
        except DecimalException:
            require(False, "LAYER2_OPEN_ORDER_INVALID")


def _leverage(gross, equity):
    with localcontext() as ctx:
        ctx.prec = 80
        return (gross / equity).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN) if gross else Decimal(0)


def _position(row):
    liquidation = row.get("liquidationPrice")
    if liquidation is not None:
        liquidation = _text(_amount(liquidation, nonnegative=True))
    return PositionSnapshotV1(
        row["symbol"], row["positionSide"], _text(_amount(row["positionAmt"])),
        _text(_amount(row.get("entryPrice"))), _text(_amount(row.get("markPrice"))),
        _text(_amount(row["notional"])), _text(_amount(row.get("unRealizedProfit"))),
        SINGLE_ASSET, None if liquidation in (None, "0") else liquidation,
    )


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    context: AccountContextV1
    positions: tuple[PositionExposureV1, ...]
    risk: AccountRiskSnapshotV1 | None = None
    position_snapshots: tuple[PositionSnapshotV1, ...] = ()
    open_orders: OpenOrdersSnapshotV1 | None = None

    def to_json_object(self):
        data = {"context": self.context.to_json_object(), "positions": [asdict(row) for row in self.positions]}
        if self.risk is not None:
            data.update(risk=asdict(self.risk), position_snapshots=[asdict(row) for row in self.position_snapshots])
        if self.open_orders is not None:
            data["open_orders"] = self.open_orders.to_json_object()
        return data


def normalize_account_capture(capture: AccountCapture) -> AccountSnapshot:
    """Project bounded open positions and portfolio totals, plus per-universe exposures."""
    account = capture._read_json(ACCOUNT)
    balances = _rows(capture._read_json(BALANCE))
    risk = _rows(capture._read_json(POSITION_RISK))
    require(type(account) is dict and account.get("multiAssetsMargin") is False,
            "LAYER2_SETTLEMENT_UNSUPPORTED")
    usdt = [row for row in balances if row.get("asset") == "USDT"]
    require(len(usdt) == 1, "LAYER2_USDT_BALANCE_REQUIRED")
    equity = _amount(account.get("totalMarginBalance"), nonnegative=True)
    margin = _amount(account.get("totalInitialMargin"), nonnegative=True)
    available = _amount(account.get("availableBalance"), nonnegative=True)
    require(available == _amount(usdt[0].get("availableBalance"), nonnegative=True), "LAYER2_BALANCE_CONFLICT")

    with localcontext() as ctx:
        ctx.prec = 80
        zero = Decimal(0)
        gross = net = zero
        scoped = dict.fromkeys(capture.approval.symbols, (zero, zero))
        seen = set()
        active_sides = {}
        details = []
        complete_details = True
        for row in risk:
            symbol, side = row.get("symbol"), row.get("positionSide")
            require(type(symbol) is str and side in ("BOTH", "LONG", "SHORT")
                    and (symbol, side) not in seen, "LAYER2_POSITION_IDENTITY")
            seen.add((symbol, side))
            amount = _amount(row.get("positionAmt"))
            exposure = _amount(row.get("notional"))
            require((amount == exposure == 0) or (amount * exposure > 0), "LAYER2_POSITION_SIGN")
            if not exposure:
                continue
            require(is_symbol(symbol) and (side == "BOTH" or (side == "LONG") == (exposure > 0)),
                    "LAYER2_POSITION_UNSUPPORTED")
            prior_sides = active_sides.setdefault(symbol, set())
            require(not prior_sides or ("BOTH" not in prior_sides and side != "BOTH"), "LAYER2_POSITION_SIDE_CONFLICT")
            prior_sides.add(side)
            if capture.approval.fixture_port is None or any(
                field in row for field in ("entryPrice", "markPrice", "unRealizedProfit", "liquidationPrice")
            ):
                details.append(_position(row))
            else:
                complete_details = False
            gross += exposure.copy_abs()
            net += exposure
            if symbol in scoped:
                symbol_gross, symbol_net = scoped[symbol]
                scoped[symbol] = symbol_gross + exposure.copy_abs(), symbol_net + exposure
        require(equity > 0 or gross == 0, "LAYER2_EQUITY_REQUIRED")
        leverage = _leverage(gross, equity)
        context = AccountContextV1(
            ACCOUNT_SCHEMA, "FRESH", utc_timestamp(capture.captured_ms), _text(gross), _text(net),
            _text(leverage), _text(margin), _text(available),
        )
        positions = tuple(PositionExposureV1(symbol, _text(pair[0]), _text(pair[1])) for symbol, pair in scoped.items())
        if not complete_details:
            return AccountSnapshot(context, positions)
        summary = AccountRiskSnapshotV1(
            RISK_SCHEMA, context.as_of_utc, "FRESH", SINGLE_ASSET, _text(equity), _text(available), _text(margin),
            _text(gross), _text(net), _text(leverage), len(details),
        )
    return AccountSnapshot(context, positions, summary, tuple(sorted(details, key=lambda row: (row.symbol, row.side))))


def _validate_snapshot(data, approval: Layer2Approval, captured_ms):
    legacy = {"context", "positions"}
    risk_fields = legacy | {"risk", "position_snapshots"}
    require(type(data) is dict and (data.keys() in (risk_fields, risk_fields | {"open_orders"})
            or (approval.fixture_port is not None and data.keys() == legacy)), "LAYER2_SNAPSHOT_FIELDS")
    context = validate_account_context_v1(data["context"])
    require(context.status == "FRESH" and context.as_of_utc == utc_timestamp(captured_ms), "LAYER2_SNAPSHOT_CLOCK")
    rows = _rows(data["positions"])
    require(tuple(row.get("symbol") for row in rows) == approval.symbols, "LAYER2_SNAPSHOT_UNIVERSE")
    require(all(row.keys() == {"symbol", "gross_exposure_usdt", "net_exposure_usdt"} for row in rows),
            "LAYER2_SNAPSHOT_FIELDS")
    positions = tuple(PositionExposureV1(**row) for row in rows)
    with localcontext() as ctx:
        ctx.prec = 80
        other_gross = Decimal(context.gross_exposure_usdt) - sum(Decimal(row.gross_exposure_usdt) for row in positions)
        other_net = Decimal(context.net_exposure_usdt) - sum(Decimal(row.net_exposure_usdt) for row in positions)
        require(other_net.copy_abs() <= other_gross, "LAYER2_SNAPSHOT_EXPOSURE")
    if data.keys() == legacy:
        return AccountSnapshot(context, positions)
    risk = validate_account_risk_snapshot_v1(data["risk"])
    details = tuple(validate_position_snapshot_v1(row) for row in _rows(data["position_snapshots"]))
    identities = [(row.symbol, row.side) for row in details]
    require(identities == sorted(set(identities)) and risk.open_position_count == len(details)
            and risk.freshness == context.status and risk.captured_utc == context.as_of_utc
            and all(getattr(risk, key) == getattr(context, key) for key in (
                "gross_exposure_usdt", "net_exposure_usdt", "effective_leverage",
                "initial_margin_usdt", "available_margin_usdt",
            )), "LAYER2_RISK_BINDING")
    with localcontext() as ctx:
        ctx.prec = 80
        amounts = [Decimal(row.notional_usdt) for row in details]
        require(sum(amounts) == Decimal(risk.net_exposure_usdt)
                and sum(map(abs, amounts)) == Decimal(risk.gross_exposure_usdt), "LAYER2_RISK_TOTALS")
        by_symbol = {}
        for row in details:
            by_symbol.setdefault(row.symbol, {})[row.side] = Decimal(row.notional_usdt)
        require(all("BOTH" not in sides or len(sides) == 1 for sides in by_symbol.values()),
                "LAYER2_POSITION_SIDE_CONFLICT")
        for row in positions:
            amounts = by_symbol.get(row.symbol, {}).values()
            require(sum(amounts) == Decimal(row.net_exposure_usdt)
                    and sum(map(abs, amounts)) == Decimal(row.gross_exposure_usdt), "LAYER2_RISK_TOTALS")
    orders = None
    if "open_orders" in data:
        raw = data["open_orders"]
        require(type(raw) is dict and raw.keys() == {
            "captured_utc", "normal_orders_status", "algo_orders_status", "orders",
        } and raw["captured_utc"] == context.as_of_utc, "LAYER2_OPEN_ORDERS_BINDING")
        orders = OpenOrdersSnapshotV1(**(raw | {
            "orders": tuple(validate_open_order_snapshot_v1(row) for row in _rows(raw["orders"])),
        }))
    return AccountSnapshot(context, positions, risk, details, orders)


def capture_guardian_context(policy, store, approval, *, clock=None, boot=None):
    transport = Layer2Transport(policy, store, clock=clock, boot=boot)
    with transport.capture_guardian(approval) as capture:
        try:
            snapshot = normalize_account_capture(capture)
        except DecimalException:
            require(False, "LAYER2_SNAPSHOT_INVALID")
        try:
            orders = normalize_open_orders_capture(capture)
        except (SourceBlocked, DecimalException):
            orders = None
        snapshot = replace(snapshot, open_orders=orders)
        AccountContextCache.save(capture, snapshot)
    return snapshot, orders


def refresh_account_cache(policy, store, *, clock=None, boot=None):
    transport = Layer2Transport(policy, store, clock=clock, boot=boot)
    with transport.capture() as capture:
        try:
            snapshot = normalize_account_capture(capture)
            AccountContextCache.save(capture, snapshot)
        except DecimalException:
            snapshot = None
        require(snapshot is not None, "LAYER2_SNAPSHOT_INVALID")
    return snapshot


class AccountContextCache:
    """One canonical aggregate snapshot, bound to the exact approval and TTL."""

    def __init__(self, store):
        self.store = store

    @staticmethod
    def save(capture: AccountCapture, snapshot: AccountSnapshot):
        data = snapshot.to_json_object()
        _validate_snapshot(data, capture.approval, capture.captured_ms)
        payload = encode(data)
        raw = payload.encode("utf-8")
        require(len(raw) <= MAX_SNAPSHOT_BYTES, "LAYER2_SNAPSHOT_SIZE")
        binding = (capture.approval.sha256, capture.captured_ms, capture.captured.mono_ms, capture.boot)
        capture._db.execute(
            "INSERT OR REPLACE INTO account_snapshot VALUES (1,?,?,?,?,?,?)",
            (*binding, payload, _snapshot_pin(*binding, payload)),
        )
        Layer2Store.finish_capture(capture._db, ACCOUNT_CAPTURE, "AVAILABLE", pending_only=True)

    def read(self, approval, clock, boot):
        with self.store.connection() as db:
            self.store.require_snapshot_available(db)
            row = db.execute(
                """SELECT approval_sha256,captured_ms,captured_mono_ms,boot,payload,sha256 FROM account_snapshot
                   WHERE id=1 AND length(CAST(payload AS BLOB))<=?""", (MAX_SNAPSHOT_BYTES,),
            ).fetchone()
            require(row is not None, "LAYER2_SNAPSHOT_UNAVAILABLE")
            stamp = clock.sample()
            self.store.require_ready(db, stamp, boot)
            approval_sha, captured, captured_mono, captured_boot, payload, pin = row
            require(
                approval_sha == approval.sha256 and type(captured) is int
                and approval.not_before_ms <= captured <= stamp.wall_ms
                and type(captured_mono) is int and captured_mono >= 0 and type(captured_boot) is str
                and type(payload) is str and type(pin) is str
                and hmac.compare_digest(_snapshot_pin(approval_sha, captured, captured_mono, captured_boot, payload), pin),
                "LAYER2_SNAPSHOT_BINDING",
            )
            try:
                data = json.loads(payload)
                require(encode(data) == payload, "LAYER2_SNAPSHOT_CANONICAL")
                snapshot = _validate_snapshot(data, approval, captured)
            except (ValueError, TypeError, RecursionError):
                snapshot = None
            require(snapshot is not None, "LAYER2_SNAPSHOT_INVALID")
        age = stamp.wall_ms - captured
        if boot == captured_boot:
            check_elapsed(Sample(captured, captured_mono), stamp, TIMING_MODEL)
            age = max(age, stamp.mono_ms - captured_mono)
        if age >= approval.cache_ttl_seconds * 1000:
            return replace(snapshot, context=replace(snapshot.context, status="STALE"),
                           risk=replace(snapshot.risk, freshness="STALE") if snapshot.risk else None)
        return snapshot


def _snapshot_pin(approval_sha, captured_ms, captured_mono_ms, boot, payload):
    return sha256(encode([approval_sha, captured_ms, captured_mono_ms, boot, payload]).encode("utf-8")).hexdigest()
