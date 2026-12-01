"""Normalize and cache secret-free USD-M account aggregates for Layer 2."""

from dataclasses import asdict, dataclass, replace
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
import hmac
import json
import re

from quant_transport.clock import Sample, TIMING_MODEL, check_elapsed
from quant_transport.layer2 import ACCOUNT, BALANCE, POSITION_RISK, AccountCapture, Layer2Approval
from quant_transport.routes import is_symbol, require

from .model import encode
from .monitoring_contracts import ACCOUNT_SCHEMA, AccountContextV1, utc_timestamp, validate_account_context_v1

MAX_ROWS = 2048
MAX_SNAPSHOT_BYTES = 8192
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
class AccountSnapshot:
    context: AccountContextV1
    positions: tuple[PositionExposureV1, ...]

    def to_json_object(self):
        return {"context": self.context.to_json_object(), "positions": [asdict(row) for row in self.positions]}


def normalize_account_capture(capture: AccountCapture) -> AccountSnapshot:
    """Project only typed USDT amounts and universe-scoped position exposures."""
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
            gross += exposure.copy_abs()
            net += exposure
            if symbol in scoped:
                symbol_gross, symbol_net = scoped[symbol]
                scoped[symbol] = symbol_gross + exposure.copy_abs(), symbol_net + exposure
        require(equity > 0 or gross == 0, "LAYER2_EQUITY_REQUIRED")
        leverage = (gross / equity).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN) if gross else zero
        context = AccountContextV1(
            ACCOUNT_SCHEMA, "FRESH", utc_timestamp(capture.captured_ms), _text(gross), _text(net),
            _text(leverage), _text(margin), _text(available),
        )
        positions = tuple(PositionExposureV1(symbol, _text(pair[0]), _text(pair[1])) for symbol, pair in scoped.items())
    return AccountSnapshot(context, positions)


def _validate_snapshot(data, approval: Layer2Approval, captured_ms):
    require(type(data) is dict and data.keys() == {"context", "positions"}, "LAYER2_SNAPSHOT_FIELDS")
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
    return AccountSnapshot(context, positions)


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
            return replace(snapshot, context=replace(snapshot.context, status="STALE"))
        return snapshot


def _snapshot_pin(approval_sha, captured_ms, captured_mono_ms, boot, payload):
    return sha256(encode([approval_sha, captured_ms, captured_mono_ms, boot, payload]).encode("utf-8")).hexdigest()
