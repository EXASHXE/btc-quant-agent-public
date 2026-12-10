"""Stage 8 account snapshot, risk policy, and overlay contracts (strictly offline)."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from quant_core.model import VENUE as CORE_VENUE
from quant_core.model import digest

from ._primitives import BridgeError

CONTRACT_ID = "S8_QUANT_AGENT_CONTEXT_V1"
ACCOUNT_SNAPSHOT_SCHEMA = "S8_ACCOUNT_SNAPSHOT_V1"
ACCOUNT_POLICY_SCHEMA = "S8_ACCOUNT_RISK_POLICY_INPUT_V1"
ACCOUNT_OVERLAY_SCHEMA = "S8_ACCOUNT_SUITABILITY_OVERLAY_V1"
VENUE = CORE_VENUE

# Permanently locked in Wave C offline scope; Layer 3 TRADE does not exist.
LAYER2_LIVE_AUTHORIZED: bool = False

RADAR_SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT"})
SYNTHETIC_ACCOUNT_BANNER = "演练 SYNTHETIC_ACCOUNT · NOT_A_REAL_ACCOUNT"
SYNTHETIC_MARKET_BANNER = "演练 SYNTHETIC · NOT_A_REAL_TRADE_SIGNAL"
REFERENCE_DISCLAIMER = "PRE_COST_EXCHANGE_FILTER_UNCHECKED_REFERENCE_NOT_AN_ORDER"

DECIMAL_RE = re.compile(r"^[+-]?\d{1,30}(?:\.\d{1,30})?$")
POSITIVE_DECIMAL_RE = re.compile(r"^(?:0*[1-9]\d{0,29}(?:\.\d{1,30})?|0+\.0*[1-9]\d{0,29})$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ANY_SYMBOL_RE = re.compile(r"^[A-Z0-9]{4,24}$")
ASSET_RE = re.compile(r"^[A-Z0-9]{2,16}$")
FIXTURE_ID_RE = re.compile(r"^FX-[0-9]{2}[a-z0-9_-]*$")
ENDPOINT_PATH_RE = re.compile(r"^/fapi/v[123]/[A-Za-z0-9/_-]+$")

SOURCE_LANES = frozenset({"SYNTHETIC_FIXTURE", "LAYER2_READONLY_SNAPSHOT"})
EVIDENCE_TAGS = frozenset({"SYNTHETIC_ACCOUNT_ONLY", "PERSONAL_ACCOUNT_READONLY_GENUINE"})
POSITION_MODES = frozenset({"ONE_WAY", "HEDGE", "UNKNOWN"})
POSITION_SIDES = frozenset({"BOTH", "LONG", "SHORT"})
MARGIN_TYPES = frozenset({"ISOLATED", "CROSS", "UNKNOWN"})
SETTLEMENT_MODES = frozenset({"SINGLE_ASSET_USDT", "MULTI_ASSET", "UNKNOWN"})
ORDER_SIDES = frozenset({"BUY", "SELL"})
ORDER_TYPES = frozenset(
    {
        "LIMIT",
        "MARKET",
        "STOP",
        "STOP_MARKET",
        "TAKE_PROFIT",
        "TAKE_PROFIT_MARKET",
        "TRAILING_STOP_MARKET",
        "OTHER",
    }
)
WORKING_TYPES = frozenset({"MARK_PRICE", "CONTRACT_PRICE", "UNKNOWN"})
ORDER_STATUSES = frozenset({"NEW", "PARTIALLY_FILLED"})
INCOME_COMPLETENESS = frozenset({"COMPLETE", "PARTIAL", "UNAVAILABLE"})
POLICY_SOURCES = frozenset(
    {"UNCONFIGURED_DEFAULTS", "OPERATOR_LOCAL_CONFIG", "SYNTHETIC_TEST_POLICY"}
)
MARKET_STATUSES = frozenset(
    {"EXECUTABLE", "WATCH", "INVALID", "NO_SETUP", "NOT_EVALUATED", "SOURCE_BLOCKED"}
)
SUITABILITY_STATUSES = frozenset(
    {
        "NOT_APPLICABLE_MARKET_NOT_EXECUTABLE",
        "ACCOUNT_UNAVAILABLE",
        "ACCOUNT_STALE",
        "BLOCKED_BY_ACCOUNT_POLICY",
        "CAUTION_EXISTING_EXPOSURE",
        "LIMITS_UNCONFIGURED_UNKNOWN",
        "SUITABLE_WITH_CONFIGURED_LIMITS",
    }
)
FRESHNESS_STATUSES = frozenset(
    {
        "FRESH_WITHIN_CONFIGURED_THRESHOLD",
        "STALE_EXCEEDS_CONFIGURED_THRESHOLD",
        "UNKNOWN_NO_THRESHOLD_CONFIGURED",
        "UNKNOWN_MISSING_VENUE_TIMESTAMP",
        "UNKNOWN_CLOCK_SKEW",
    }
)
STOP_PROTECTION_STATUSES = frozenset(
    {
        "VERIFIED_FULL_STOP_MARKET",
        "PARTIAL_STOP_COVERAGE",
        "CANDIDATE_QTY_UNKNOWN",
        "INVALID_NONPROTECTIVE_TRIGGER",
        "UNCERTAIN_STOP_LIMIT_EXECUTION",
        "NO_PROTECTIVE_STOP",
    }
)
UNPROTECTED_STOP_STATUSES = frozenset(
    {
        "PARTIAL_STOP_COVERAGE",
        "CANDIDATE_QTY_UNKNOWN",
        "INVALID_NONPROTECTIVE_TRIGGER",
        "UNCERTAIN_STOP_LIMIT_EXECUTION",
        "NO_PROTECTIVE_STOP",
    }
)
DIRECTIONS = frozenset({"LONG", "SHORT"})

_SNAPSHOT_KEYS = frozenset(
    {
        "schema",
        "snapshot_id",
        "venue",
        "provenance",
        "captured_local_ms",
        "venue_update_ms",
        "account_modes",
        "collateral_summary",
        "assets",
        "positions",
        "open_orders",
        "recent_income_summary",
    }
)
_PROVENANCE_KEYS = frozenset(
    {
        "source_lane",
        "evidence_tag",
        "fixture_id",
        "endpoint_receipts",
        "snapshot_sha256",
        "redaction_status",
    }
)
_ENDPOINT_RECEIPT_KEYS = frozenset(
    {"http_method", "endpoint_path", "http_status", "received_local_ms", "payload_sha256"}
)
_ACCOUNT_MODES_KEYS = frozenset({"position_mode", "multi_assets_margin", "fee_tier_label"})
_COLLATERAL_KEYS = frozenset(
    {
        "settlement_mode",
        "total_wallet_balance_usdt",
        "total_unrealized_pnl_usdt",
        "total_margin_balance_usdt",
        "available_balance_usdt",
        "total_initial_margin_usdt",
        "total_maint_margin_usdt",
    }
)
_ASSET_KEYS = frozenset(
    {
        "asset",
        "wallet_balance",
        "unrealized_profit",
        "margin_balance",
        "available_balance",
        "max_withdraw_amount",
        "margin_available",
        "is_credit_asset",
    }
)
_POSITION_KEYS = frozenset(
    {
        "symbol",
        "in_quant_radar_universe",
        "position_side",
        "margin_type",
        "position_amt",
        "entry_price",
        "break_even_price",
        "mark_price",
        "liquidation_price",
        "unrealized_pnl",
        "notional_usdt",
        "leverage",
        "isolated_margin",
        "isolated_wallet",
        "update_time_ms",
    }
)
_ORDER_KEYS = frozenset(
    {
        "client_order_id_sha256",
        "symbol",
        "position_side",
        "side",
        "order_type",
        "reduce_only",
        "close_position",
        "price",
        "stop_price",
        "orig_qty",
        "executed_qty",
        "working_type",
        "status",
        "update_time_ms",
    }
)
_INCOME_KEYS = frozenset(
    {
        "window_start_ms",
        "window_end_ms",
        "realized_pnl_usdt",
        "commission_usdt",
        "funding_fee_usdt",
        "net_realized_usdt",
        "completeness",
    }
)
_POLICY_KEYS = frozenset(
    {
        "schema",
        "policy_source",
        "max_snapshot_age_ms",
        "max_account_gross_notional_usdt",
        "max_account_leverage_ratio",
        "max_symbol_notional_usdt",
        "max_single_trade_risk_usdt",
        "max_single_trade_risk_pct_equity",
        "max_daily_realized_loss_usdt",
        "max_concurrent_open_positions",
        "allow_adding_to_existing_symbol",
        "allow_opposite_direction_hedge",
        "require_existing_positions_stop_protected",
    }
)
_POLICY_DECIMAL_FIELDS = (
    "max_account_gross_notional_usdt",
    "max_account_leverage_ratio",
    "max_symbol_notional_usdt",
    "max_single_trade_risk_usdt",
    "max_single_trade_risk_pct_equity",
    "max_daily_realized_loss_usdt",
)
_POLICY_BOOL_FIELDS = (
    "allow_adding_to_existing_symbol",
    "allow_opposite_direction_hedge",
    "require_existing_positions_stop_protected",
)


def _require(ok: object, code: str) -> None:
    if not ok:
        raise BridgeError(code)


def dec_str(value: Decimal) -> str:
    """Format a finite Decimal as canonical base-10 string without scientific notation."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    normalized = Decimal(0) if value == 0 else value
    rendered = format(normalized, "f")
    if rendered.startswith("-0") and Decimal(rendered) == 0:
        rendered = "0"
    if not DECIMAL_RE.fullmatch(rendered):
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    return rendered


def parse_decimal_str(
    value: object,
    *,
    nullable: bool = False,
    positive: bool = False,
    nonnegative: bool = False,
    error_code: str = "ACCOUNT_SNAPSHOT_INVALID",
) -> Decimal | None:
    """Parse canonical base-10 Decimal string; strictly rejects float, bool, int, NaN, Inf."""
    if value is None:
        if nullable:
            return None
        raise BridgeError(error_code)
    if type(value) is not str or not DECIMAL_RE.fullmatch(value):
        raise BridgeError(error_code)
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise BridgeError(error_code) from exc
    if not parsed.is_finite():
        raise BridgeError(error_code)
    if positive and parsed <= 0:
        raise BridgeError(error_code)
    if nonnegative and parsed < 0:
        raise BridgeError(error_code)
    return parsed


def require_positive_epoch_ms(
    value: object,
    *,
    nullable: bool = False,
    error_code: str = "ACCOUNT_SNAPSHOT_INVALID",
) -> int | None:
    """Validate positive 64-bit signed epoch milliseconds, strictly rejecting bools."""
    if value is None:
        if nullable:
            return None
        raise BridgeError(error_code)
    if type(value) is not int or not 1 <= value < 2**63:
        raise BridgeError(error_code)
    return value


def _require_sha256(
    value: object,
    *,
    nullable: bool = False,
    error_code: str = "ACCOUNT_SNAPSHOT_INVALID",
) -> str | None:
    if value is None:
        if nullable:
            return None
        raise BridgeError(error_code)
    if type(value) is not str or not SHA256_RE.fullmatch(value):
        raise BridgeError(error_code)
    return value


def _require_bool(
    value: object,
    *,
    nullable: bool = False,
    error_code: str = "ACCOUNT_SNAPSHOT_INVALID",
) -> bool | None:
    if value is None:
        if nullable:
            return None
        raise BridgeError(error_code)
    if type(value) is not bool:
        raise BridgeError(error_code)
    return value


@dataclass(frozen=True, slots=True)
class AssetBalance:
    """Per-asset collateral breakdown matching S8 AssetBalance."""

    asset: str
    wallet_balance: str | None
    unrealized_profit: str | None
    margin_balance: str | None
    available_balance: str | None
    max_withdraw_amount: str | None
    margin_available: bool | None
    is_credit_asset: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AssetBalance:
        validated = validate_asset_balance(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class PositionLeg:
    """Per-symbol/per-side Binance USD-M position leg matching S8 PositionLeg."""

    symbol: str
    in_quant_radar_universe: bool
    position_side: str
    margin_type: str
    position_amt: str
    entry_price: str | None
    break_even_price: str | None
    mark_price: str | None
    liquidation_price: str | None
    unrealized_pnl: str | None
    notional_usdt: str | None
    leverage: str | None
    isolated_margin: str | None
    isolated_wallet: str | None
    update_time_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PositionLeg:
        validated = validate_position_leg(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class OpenOrderView:
    """Read-only active order view matching S8 OpenOrderView."""

    client_order_id_sha256: str | None
    symbol: str
    position_side: str
    side: str
    order_type: str
    reduce_only: bool | None
    close_position: bool | None
    price: str | None
    stop_price: str | None
    orig_qty: str | None
    executed_qty: str | None
    working_type: str
    status: str
    update_time_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OpenOrderView:
        validated = validate_open_order(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class RecentIncomeSummary:
    """Bounded realized PnL / fee / funding window matching S8 RecentIncomeSummary."""

    window_start_ms: int
    window_end_ms: int
    realized_pnl_usdt: str | None
    commission_usdt: str | None
    funding_fee_usdt: str | None
    net_realized_usdt: str | None
    completeness: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecentIncomeSummary:
        validated = validate_recent_income_summary(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class AccountSnapshotV1:
    """Point-in-time read-only Binance USD-M account snapshot."""

    schema: str
    snapshot_id: str
    venue: str
    provenance: dict[str, Any]
    captured_local_ms: int
    venue_update_ms: int | None
    account_modes: dict[str, Any]
    collateral_summary: dict[str, Any]
    assets: list[dict[str, Any]]
    positions: list[dict[str, Any]]
    open_orders: list[dict[str, Any]]
    recent_income_summary: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return deepcopy(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountSnapshotV1:
        validated = validate_account_snapshot(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class AccountRiskPolicyInputV1:
    """Optional personal account risk policy; all limits default to None (UNKNOWN)."""

    schema: str = ACCOUNT_POLICY_SCHEMA
    policy_source: str = "UNCONFIGURED_DEFAULTS"
    max_snapshot_age_ms: int | None = None
    max_account_gross_notional_usdt: str | None = None
    max_account_leverage_ratio: str | None = None
    max_symbol_notional_usdt: str | None = None
    max_single_trade_risk_usdt: str | None = None
    max_single_trade_risk_pct_equity: str | None = None
    max_daily_realized_loss_usdt: str | None = None
    max_concurrent_open_positions: int | None = None
    allow_adding_to_existing_symbol: bool | None = None
    allow_opposite_direction_hedge: bool | None = None
    require_existing_positions_stop_protected: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountRiskPolicyInputV1:
        validated = validate_account_risk_policy(data)
        return cls(**validated)


@dataclass(frozen=True, slots=True)
class AccountSuitabilityOverlayV1:
    """Deterministic account suitability overlay matching S8_ACCOUNT_SUITABILITY_OVERLAY_V1."""

    schema: str
    overlay_sha256: str
    query_now_ms: int
    market_card_anchor: dict[str, Any]
    account_snapshot_anchor: dict[str, Any]
    policy_source: str
    stop_protection_policy_enforced: bool
    suitability_status: str
    limits_coverage: str
    unconfigured_limits: list[str]
    blocking_reasons: list[str]
    warnings: list[str]
    portfolio_metrics: dict[str, Any]
    symbol_exposure: dict[str, Any]
    position_stop_assessments: list[dict[str, Any]]
    unprotected_positions: list[dict[str, Any]]
    passive_plan_reference: dict[str, Any] | None
    safety_invariants: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return deepcopy(asdict(self))


def unconfigured_policy() -> dict[str, Any]:
    """Return the canonical all-None UNCONFIGURED_DEFAULTS policy dictionary."""
    return AccountRiskPolicyInputV1().to_dict()


def compute_snapshot_digest(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 excluding snapshot_id and provenance.snapshot_sha256."""
    if type(payload) is not dict:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    cloned = deepcopy(payload)
    cloned.pop("snapshot_id", None)
    provenance = cloned.get("provenance")
    if type(provenance) is dict:
        provenance.pop("snapshot_sha256", None)
    try:
        return digest(cloned)
    except TypeError as exc:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID") from exc


def seal_snapshot(payload: dict[str, Any], *, validate: bool = True) -> dict[str, Any]:
    """Populate snapshot_id and provenance.snapshot_sha256 and optionally validate."""
    if type(payload) is not dict or type(payload.get("provenance")) is not dict:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    sealed = deepcopy(payload)
    sha = compute_snapshot_digest(sealed)
    sealed["snapshot_id"] = sha
    sealed["provenance"]["snapshot_sha256"] = sha
    if validate:
        return validate_account_snapshot(sealed)
    return sealed


def validate_asset_balance(asset: object) -> dict[str, Any]:
    """Validate one AssetBalance entry strictly against S8 schema."""
    if type(asset) is not dict or set(asset) != _ASSET_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    sym = asset["asset"]
    _require(type(sym) is str and ASSET_RE.fullmatch(sym), "ACCOUNT_SNAPSHOT_INVALID")
    for field in (
        "wallet_balance",
        "unrealized_profit",
        "margin_balance",
        "available_balance",
        "max_withdraw_amount",
    ):
        parse_decimal_str(asset[field], nullable=True)
    _require_bool(asset["margin_available"], nullable=True)
    _require_bool(asset["is_credit_asset"], nullable=False)
    return deepcopy(asset)


def validate_position_leg(leg: object) -> dict[str, Any]:
    """Validate one PositionLeg including exact radar flag and LONG/SHORT sign rules."""
    if type(leg) is not dict or set(leg) != _POSITION_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    symbol = leg["symbol"]
    _require(type(symbol) is str and ANY_SYMBOL_RE.fullmatch(symbol), "ACCOUNT_SNAPSHOT_INVALID")
    in_radar = _require_bool(leg["in_quant_radar_universe"], nullable=False)
    _require(in_radar == (symbol in RADAR_SYMBOLS), "ACCOUNT_SNAPSHOT_INVALID")
    side = leg["position_side"]
    _require(type(side) is str and side in POSITION_SIDES, "ACCOUNT_SNAPSHOT_INVALID")
    margin_type = leg["margin_type"]
    _require(type(margin_type) is str and margin_type in MARGIN_TYPES, "ACCOUNT_SNAPSHOT_INVALID")
    amt = parse_decimal_str(leg["position_amt"], nullable=False)
    assert amt is not None
    if side == "LONG" and amt < 0:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    if side == "SHORT" and amt > 0:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    for field in (
        "entry_price",
        "break_even_price",
        "mark_price",
        "liquidation_price",
        "unrealized_pnl",
        "notional_usdt",
        "leverage",
        "isolated_margin",
        "isolated_wallet",
    ):
        parse_decimal_str(leg[field], nullable=True)
    require_positive_epoch_ms(leg["update_time_ms"], nullable=True)
    return deepcopy(leg)


def validate_open_order(order: object) -> dict[str, Any]:
    """Validate one OpenOrderView with mandatory S8D-R01 semantic domain rules."""
    if type(order) is not dict or set(order) != _ORDER_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    _require_sha256(order["client_order_id_sha256"], nullable=True)
    symbol = order["symbol"]
    _require(type(symbol) is str and ANY_SYMBOL_RE.fullmatch(symbol), "ACCOUNT_SNAPSHOT_INVALID")
    _require(
        type(order["position_side"]) is str and order["position_side"] in POSITION_SIDES,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    _require(type(order["side"]) is str and order["side"] in ORDER_SIDES, "ACCOUNT_SNAPSHOT_INVALID")
    _require(
        type(order["order_type"]) is str and order["order_type"] in ORDER_TYPES,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    _require_bool(order["reduce_only"], nullable=True)
    close_pos = _require_bool(order["close_position"], nullable=True)
    _require(
        type(order["working_type"]) is str and order["working_type"] in WORKING_TYPES,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    _require(
        type(order["status"]) is str and order["status"] in ORDER_STATUSES,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    require_positive_epoch_ms(order["update_time_ms"], nullable=True)

    # S8D-R01 Conditions 1, 2 & 4: positive stop_price, nonnegative qty, no contradictory or
    # exhausted active order quantities.
    parse_decimal_str(order["price"], nullable=True, nonnegative=True)
    parse_decimal_str(order["stop_price"], nullable=True, positive=True)
    orig_qty = parse_decimal_str(order["orig_qty"], nullable=True, nonnegative=True)
    executed_qty = parse_decimal_str(order["executed_qty"], nullable=True, nonnegative=True)
    if orig_qty is not None and executed_qty is not None and executed_qty > orig_qty:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    if close_pos is not True:
        if orig_qty is not None and orig_qty <= 0:
            raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
        if orig_qty is not None and executed_qty is not None and executed_qty == orig_qty:
            raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    return deepcopy(order)


def validate_recent_income_summary(summary: object) -> dict[str, Any] | None:
    """Validate optional RecentIncomeSummary block."""
    if summary is None:
        return None
    if type(summary) is not dict or set(summary) != _INCOME_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    start_ms = require_positive_epoch_ms(summary["window_start_ms"], nullable=False)
    end_ms = require_positive_epoch_ms(summary["window_end_ms"], nullable=False)
    assert start_ms is not None and end_ms is not None
    _require(end_ms >= start_ms, "ACCOUNT_SNAPSHOT_INVALID")
    for field in (
        "realized_pnl_usdt",
        "commission_usdt",
        "funding_fee_usdt",
        "net_realized_usdt",
    ):
        parse_decimal_str(summary[field], nullable=True)
    _require(
        type(summary["completeness"]) is str and summary["completeness"] in INCOME_COMPLETENESS,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    return deepcopy(summary)


def _validate_endpoint_receipt(receipt: object) -> None:
    if type(receipt) is not dict or set(receipt) != _ENDPOINT_RECEIPT_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    _require(receipt["http_method"] == "GET", "ACCOUNT_SNAPSHOT_INVALID")
    path = receipt["endpoint_path"]
    _require(type(path) is str and ENDPOINT_PATH_RE.fullmatch(path), "ACCOUNT_SNAPSHOT_INVALID")
    status = receipt["http_status"]
    _require(type(status) is int and 100 <= status <= 599, "ACCOUNT_SNAPSHOT_INVALID")
    require_positive_epoch_ms(receipt["received_local_ms"], nullable=False)
    _require_sha256(receipt["payload_sha256"], nullable=False)


def _validate_provenance(provenance: object, snapshot_id: str) -> None:
    if type(provenance) is not dict or set(provenance) != _PROVENANCE_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    lane = provenance["source_lane"]
    tag = provenance["evidence_tag"]
    _require(type(lane) is str and lane in SOURCE_LANES, "ACCOUNT_SNAPSHOT_INVALID")
    _require(type(tag) is str and tag in EVIDENCE_TAGS, "ACCOUNT_SNAPSHOT_INVALID")
    _require(provenance["redaction_status"] == "NO_SECRETS_PRESENT", "ACCOUNT_SNAPSHOT_INVALID")
    snap_sha = _require_sha256(provenance["snapshot_sha256"], nullable=False)
    _require(snap_sha == snapshot_id, "ACCOUNT_SNAPSHOT_INVALID")

    if lane == "LAYER2_READONLY_SNAPSHOT":
        # Fail closed when Wave C Layer 2 live gate is disabled.
        if not LAYER2_LIVE_AUTHORIZED:
            raise BridgeError("ACCOUNT_LAYER2_NOT_AUTHORIZED")
        _require(tag == "PERSONAL_ACCOUNT_READONLY_GENUINE", "ACCOUNT_SNAPSHOT_INVALID")
        _require(provenance["fixture_id"] is None, "ACCOUNT_SNAPSHOT_INVALID")
        receipts = provenance["endpoint_receipts"]
        _require(type(receipts) is list and len(receipts) >= 1, "ACCOUNT_SNAPSHOT_INVALID")
        for item in receipts:
            _validate_endpoint_receipt(item)
    else:
        _require(tag == "SYNTHETIC_ACCOUNT_ONLY", "ACCOUNT_SNAPSHOT_INVALID")
        fid = provenance["fixture_id"]
        _require(type(fid) is str and FIXTURE_ID_RE.fullmatch(fid), "ACCOUNT_SNAPSHOT_INVALID")
        _require(provenance["endpoint_receipts"] is None, "ACCOUNT_SNAPSHOT_INVALID")


def validate_account_snapshot(snapshot: AccountSnapshotV1 | dict[str, Any]) -> dict[str, Any]:
    """Validate an AccountSnapshotV1 dict/dataclass and enforce the Layer 2 fail-closed gate."""
    raw = snapshot.to_dict() if isinstance(snapshot, AccountSnapshotV1) else snapshot
    if type(raw) is not dict or set(raw) != _SNAPSHOT_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    _require(raw["schema"] == ACCOUNT_SNAPSHOT_SCHEMA, "ACCOUNT_SNAPSHOT_INVALID")
    _require(raw["venue"] == VENUE, "ACCOUNT_SNAPSHOT_INVALID")
    snapshot_id = _require_sha256(raw["snapshot_id"], nullable=False)
    assert snapshot_id is not None

    _validate_provenance(raw["provenance"], snapshot_id)
    require_positive_epoch_ms(raw["captured_local_ms"], nullable=False)
    require_positive_epoch_ms(raw["venue_update_ms"], nullable=True)

    modes = raw["account_modes"]
    if type(modes) is not dict or set(modes) != _ACCOUNT_MODES_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    _require(
        type(modes["position_mode"]) is str and modes["position_mode"] in POSITION_MODES,
        "ACCOUNT_SNAPSHOT_INVALID",
    )
    multi = _require_bool(modes["multi_assets_margin"], nullable=True)
    fee_label = modes["fee_tier_label"]
    _require(
        fee_label is None or (type(fee_label) is str and len(fee_label) <= 64),
        "ACCOUNT_SNAPSHOT_INVALID",
    )

    collateral = raw["collateral_summary"]
    if type(collateral) is not dict or set(collateral) != _COLLATERAL_KEYS:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")
    settlement = collateral["settlement_mode"]
    _require(type(settlement) is str and settlement in SETTLEMENT_MODES, "ACCOUNT_SNAPSHOT_INVALID")
    expected_settlement = (
        "MULTI_ASSET"
        if multi is True
        else "SINGLE_ASSET_USDT"
        if multi is False
        else "UNKNOWN"
    )
    _require(settlement == expected_settlement, "ACCOUNT_SNAPSHOT_INVALID")
    for field in (
        "total_wallet_balance_usdt",
        "total_unrealized_pnl_usdt",
        "total_margin_balance_usdt",
        "available_balance_usdt",
        "total_initial_margin_usdt",
        "total_maint_margin_usdt",
    ):
        parse_decimal_str(collateral[field], nullable=True)

    for list_field in ("assets", "positions", "open_orders"):
        _require(type(raw[list_field]) is list, "ACCOUNT_SNAPSHOT_INVALID")

    validated_assets = [validate_asset_balance(item) for item in raw["assets"]]
    validated_positions = [validate_position_leg(item) for item in raw["positions"]]
    validated_orders = [validate_open_order(item) for item in raw["open_orders"]]
    validated_income = validate_recent_income_summary(raw["recent_income_summary"])

    if compute_snapshot_digest(raw) != snapshot_id:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")

    return {
        "schema": ACCOUNT_SNAPSHOT_SCHEMA,
        "snapshot_id": snapshot_id,
        "venue": VENUE,
        "provenance": deepcopy(raw["provenance"]),
        "captured_local_ms": raw["captured_local_ms"],
        "venue_update_ms": raw["venue_update_ms"],
        "account_modes": deepcopy(modes),
        "collateral_summary": deepcopy(collateral),
        "assets": validated_assets,
        "positions": validated_positions,
        "open_orders": validated_orders,
        "recent_income_summary": validated_income,
    }


def validate_account_risk_policy(
    policy: AccountRiskPolicyInputV1 | dict[str, Any],
) -> dict[str, Any]:
    """Validate AccountRiskPolicyInputV1 strictly against S8 schema."""
    raw = policy.to_dict() if isinstance(policy, AccountRiskPolicyInputV1) else policy
    if type(raw) is not dict or set(raw) != _POLICY_KEYS:
        raise BridgeError("ACCOUNT_POLICY_INVALID")
    _require(raw["schema"] == ACCOUNT_POLICY_SCHEMA, "ACCOUNT_POLICY_INVALID")
    _require(
        type(raw["policy_source"]) is str and raw["policy_source"] in POLICY_SOURCES,
        "ACCOUNT_POLICY_INVALID",
    )

    age = raw["max_snapshot_age_ms"]
    if age is not None:
        _require(type(age) is int and 1000 <= age <= 86_400_000, "ACCOUNT_POLICY_INVALID")

    max_pos = raw["max_concurrent_open_positions"]
    if max_pos is not None:
        _require(type(max_pos) is int and 1 <= max_pos <= 100, "ACCOUNT_POLICY_INVALID")

    for field in _POLICY_DECIMAL_FIELDS:
        val = raw[field]
        if val is not None:
            _require(type(val) is str and POSITIVE_DECIMAL_RE.fullmatch(val), "ACCOUNT_POLICY_INVALID")
            parse_decimal_str(val, nullable=False, positive=True, error_code="ACCOUNT_POLICY_INVALID")

    for field in _POLICY_BOOL_FIELDS:
        _require_bool(raw[field], nullable=True, error_code="ACCOUNT_POLICY_INVALID")

    return deepcopy(raw)
