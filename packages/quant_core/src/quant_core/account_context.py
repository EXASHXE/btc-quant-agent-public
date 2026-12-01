"""Normalize and cache secret-free USD-M account aggregates for Layer 2."""

from dataclasses import asdict, dataclass, replace
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
import hmac
import json
import re

from quant_transport.clock import Sample, TIMING_MODEL, check_elapsed
from quant_transport.layer2 import ACCOUNT, BALANCE, POSITION_RISK, AccountCapture, Layer2Approval, Layer2Transport
from quant_transport.routes import is_symbol, require

from .model import encode
from .monitoring_contracts import ACCOUNT_SCHEMA, AccountContextV1, utc_timestamp, validate_account_context_v1

MAX_ROWS = 2048
MAX_SNAPSHOT_BYTES = 1024 * 1024
RISK_SCHEMA = "QUANT_ACCOUNT_RISK_SNAPSHOT_V1"
SINGLE_ASSET = "SINGLE_ASSET"
_MONEY = re.compile(r"-?[0-9]{1,24}(?:\.[0-9]{1,18})?")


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

    def to_json_object(self):
        data = {"context": self.context.to_json_object(), "positions": [asdict(row) for row in self.positions]}
        if self.risk is not None:
            data.update(risk=asdict(self.risk), position_snapshots=[asdict(row) for row in self.position_snapshots])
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
    require(type(data) is dict and (data.keys() == legacy | {"risk", "position_snapshots"}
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
    return AccountSnapshot(context, positions, risk, details)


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
            "INSERT INTO account_snapshot VALUES (1,?,?,?,?,?,?)",
            (*binding, payload, _snapshot_pin(*binding, payload)),
        )

    def read(self, approval, clock, boot):
        with self.store.connection() as db:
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
