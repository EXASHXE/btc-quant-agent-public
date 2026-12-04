"""Read-only S6 Radar V2 card-context reader and strict runtime schema validator."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

ENVELOPE_SCHEMA = "S6_CARD_CONTEXT_V1"
QUERY_RESPONSE_SCHEMA = "S6_CONTEXT_QUERY_V1"
MARKET_CONTEXT_SCHEMA = "QUANT_MARKET_CONTEXT_V1"
ATR_EXTENSION_SCHEMA = "QUANT_CAUSAL_ATR_EXT_V1"
ATR_FRAMES = ("1h", "4h")
ATR_PERIOD = 14
ATR_UNIT = "QUOTE_PRICE_USDT"
ALGORITHM_VERSION = "S6.1"
MAX_CONTEXT_BYTES = 131_072
MAX_TIMESTAMP = 9_223_372_036_854_775_807

SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"})
BASE_ASSETS = frozenset({"BTC", "ETH", "SOL", "HYPE", "LINK"})
NAMESPACES = frozenset({"LIVE_PUBLIC", "RESEARCH_OFFLINE"})
BASES = frozenset({"DURABLE_PUBLICATION", "ARCHIVE_FINAL_BAR", "SYNTHETIC"})
CONTEXT_STATUSES = frozenset({"OK", "PARTIAL", "UNAVAILABLE"})
FEATURE_ORDER = ("regime", "vp7", "vp14", "pools", "flow", "activity", "compression", "oi", "funding")
CONTEXT_REASONS = frozenset({"", *FEATURE_ORDER})
FEATURE_STATUSES = frozenset({
    "OK",
    "FEATURE_WARMUP",
    "DATA_GAP",
    "ZERO_VOLUME_WINDOW",
    "POC_AMBIGUOUS",
    "DATA_UNAVAILABLE",
    "INVALID_INPUT",
    "STALE",
})
OI_BLOCK_STATUSES = frozenset({"OK", "DATA_UNAVAILABLE"})
OI_LAG_STATUSES = frozenset({
    "OK",
    "MISSING",
    "GAP",
    "NOT_VISIBLE",
    "STALE",
    "UNIT_UNKNOWN",
    "VOLUME_VIOLATION",
    "INVALID_INPUT",
})
MARKET_STATUSES = frozenset({"EXECUTABLE", "WATCH", "INVALID", "NO_SETUP", "NOT_EVALUATED", "SOURCE_BLOCKED"})
QUERY_REASONS = frozenset({
    "",
    "CONTEXT_ABSENT",
    "CONTEXT_INVALID",
    "UNVERIFIED_BINDING",
    "SOURCE_UNAVAILABLE",
})
VP_POSITIONS = frozenset({"AT_POC", "ABOVE_VAH", "BELOW_VAL", "UPPER_VA", "LOWER_VA"})
POOL_FRAMES = frozenset({"1h", "4h"})
POOL_KINDS = frozenset({"EQH", "EQL", "SWING_PIVOT"})
SFP_SIDES = frozenset({"LONG", "SHORT"})
EXPECTED_COVERAGE = {"5m": 4032, "15m": 96, "1h": 168, "4h": 90, "1d": 45}
BLOCK_BASIS = {
    "regime": "ESTIMATED_OHLCV_PROXY",
    "vp7": "ESTIMATED_OHLCV_PROXY",
    "vp14": "ESTIMATED_OHLCV_PROXY",
    "pools": "ESTIMATED_OHLCV_PROXY",
    "flow": "ESTIMATED_OHLCV_TAKER_PROXY",
    "activity": "ESTIMATED_OHLCV_TAKER_PROXY",
    "compression": "ESTIMATED_OHLCV_TAKER_PROXY",
    "oi": "EXCHANGE_REPORTED_AGGREGATE",
    "funding": "EXCHANGE_REPORTED_AGGREGATE",
}

ENVELOPE_KEYS = frozenset({"schema", "card_id", "card_sha", "context_sha", "context"})
OPTIONAL_ENVELOPE_KEYS = frozenset({"extensions", "extensions_sha"})
ALLOWED_EXTENSION_KEYS = frozenset({"atr_v1"})
ATR_EXTENSION_KEYS = frozenset({
    "schema",
    "symbol",
    "namespace",
    "basis",
    "as_of_ms",
    "end_ms",
    "source_sha",
    "generation",
    "frames",
})
ATR_FRAME_KEYS = frozenset({
    "status",
    "reason",
    "frame",
    "period",
    "unit",
    "event_ms",
    "available_ms",
    "basis",
    "bar_count",
    "value",
})
MARKET_CONTEXT_KEYS = frozenset({
    "schema_version",
    "algorithm_version",
    "symbol",
    "namespace",
    "basis",
    "as_of_ms",
    "end_ms",
    "available_at_ms",
    "source_sha",
    "generation",
    "context_status",
    "context_reason",
    "descriptive_only",
    "candle_completeness",
    "features",
})
COVERAGE_KEYS = frozenset({"expected", "observed", "watermark_ms", "reason"})
BLOCK_KEYS = frozenset({"status", "reason", "event_ms", "available_ms", "basis", "values"})
VP_KEYS = frozenset({
    "window_bars_5m",
    "bin_width",
    "poc",
    "val",
    "vah",
    "vwap",
    "total_volume",
    "bin_count",
    "vp_position",
})
POOL_ITEM_KEYS = frozenset({
    "frame",
    "pool_kind",
    "level_price",
    "touch_count",
    "distance_bps",
    "distance_atr",
})
FLOW_KEYS = frozenset({
    "cvd_24h_ratio",
    "latest_1h_delta_ratio",
    "latest_1h_sfp_side",
    "latest_1h_sfp_status",
    "latest_1h_absorption_ratio",
    "latest_1h_cvd_divergence_D",
})
OI_LAG_KEYS = frozenset({
    "lag_ms",
    "status",
    "start_ms",
    "end_ms",
    "receipt_ms",
    "available_ms",
    "age_ms",
    "base_asset",
    "delta_base",
})
QUERY_RESPONSE_KEYS = frozenset({
    "schema",
    "card_id",
    "symbol",
    "as_of_ms",
    "account",
    "market_status",
    "context",
    "reason",
})

_DIGEST_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_DECIMAL_RE = re.compile(r"\A-?[0-9]+(?:\.[0-9]+)?\Z")
_REGIME_RE = re.compile(r"\A1D_(UP|DOWN|RANGE|TRANSITION)\|4H_(UP|DOWN|RANGE|TRANSITION)\Z")


class ContextValidationError(ValueError):
    """Raised internally when S6 card context or query response validation fails."""


def _require(condition: object, code: str) -> None:
    if not condition:
        raise ContextValidationError(code)


def _is_timestamp(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_TIMESTAMP


def _is_positive_timestamp(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAX_TIMESTAMP


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_digest(value: object) -> bool:
    return type(value) is str and _DIGEST_RE.fullmatch(value) is not None


def _is_decimal_string(value: object) -> bool:
    if type(value) is not str or _DECIMAL_RE.fullmatch(value) is None:
        return False
    try:
        return Decimal(value).is_finite()
    except (InvalidOperation, ValueError):
        return False


def _require_exact_dict(value: object, keys: frozenset[str], label: str) -> dict[str, Any]:
    _require(type(value) is dict and value.keys() == keys, label)
    assert isinstance(value, dict)
    return value


def canonical_json_bytes(value: object) -> bytes:
    """Serialize JSON canonically per S6 specification (UTF-8, sorted keys, ensure_ascii=False)."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    """Compute lowercase SHA-256 hex digest of canonical S6 JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def parse_strict_json(raw: bytes) -> Any:
    """Parse UTF-8 JSON bytes strictly, rejecting duplicate keys, floats, and non-finite constants."""

    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, val in pairs:
            _require(key not in result, "DUPLICATE_JSON_KEY")
            result[key] = val
        return result

    def reject_constant(_token: str) -> object:
        raise ContextValidationError("NONFINITE_JSON")

    def reject_float(_token: str) -> object:
        raise ContextValidationError("JSON_FLOAT_FORBIDDEN")

    try:
        text = raw.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=unique_pairs,
            parse_constant=reject_constant,
            parse_float=reject_float,
        )
    except ContextValidationError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ContextValidationError("MALFORMED_JSON") from exc


def _validate_vp_values(values: object, expected_window: int) -> None:
    obj = _require_exact_dict(values, VP_KEYS, "VP_VALUES")
    _require(type(obj["window_bars_5m"]) is int and obj["window_bars_5m"] == expected_window, "VP_WINDOW")
    for field in ("bin_width", "poc", "val", "vah", "vwap", "total_volume"):
        _require(_is_decimal_string(obj[field]), f"VP_{field}")
    _require(_is_nonneg_int(obj["bin_count"]), "VP_BIN_COUNT")
    _require(type(obj["vp_position"]) is str and obj["vp_position"] in VP_POSITIONS, "VP_POSITION")


def _validate_pool_list(items: object, label: str) -> None:
    _require(type(items) is list and len(items) <= 2, label)
    assert isinstance(items, list)
    for item in items:
        obj = _require_exact_dict(item, POOL_ITEM_KEYS, f"{label}_ITEM")
        _require(type(obj["frame"]) is str and obj["frame"] in POOL_FRAMES, "POOL_FRAME")
        _require(type(obj["pool_kind"]) is str and obj["pool_kind"] in POOL_KINDS, "POOL_KIND")
        _require(_is_decimal_string(obj["level_price"]), "POOL_LEVEL_PRICE")
        _require(type(obj["touch_count"]) is int and obj["touch_count"] >= 1, "POOL_TOUCH_COUNT")
        _require(_is_decimal_string(obj["distance_bps"]), "POOL_DISTANCE_BPS")
        _require(_is_decimal_string(obj["distance_atr"]), "POOL_DISTANCE_ATR")


def _validate_pools_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"nearest_buy_side", "nearest_sell_side"}), "POOLS_VALUES")
    _validate_pool_list(obj["nearest_buy_side"], "POOLS_BUY")
    _validate_pool_list(obj["nearest_sell_side"], "POOLS_SELL")


def _validate_flow_values(values: object) -> None:
    obj = _require_exact_dict(values, FLOW_KEYS, "FLOW_VALUES")
    _require(_is_decimal_string(obj["cvd_24h_ratio"]), "FLOW_CVD_24H")
    _require(_is_decimal_string(obj["latest_1h_delta_ratio"]), "FLOW_DELTA_1H")
    sfp_side = obj["latest_1h_sfp_side"]
    _require(sfp_side is None or (type(sfp_side) is str and sfp_side in SFP_SIDES), "FLOW_SFP_SIDE")
    sfp_status = obj["latest_1h_sfp_status"]
    _require(type(sfp_status) is str and len(sfp_status) >= 1, "FLOW_SFP_STATUS")
    for nullable_dec in ("latest_1h_absorption_ratio", "latest_1h_cvd_divergence_D"):
        val = obj[nullable_dec]
        _require(val is None or _is_decimal_string(val), f"FLOW_{nullable_dec}")


def _validate_regime_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"regime_1d_4h"}), "REGIME_VALUES")
    _require(type(obj["regime_1d_4h"]) is str and _REGIME_RE.fullmatch(obj["regime_1d_4h"]) is not None,
             "REGIME_VALUE")


def _validate_activity_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"signed", "absolute"}), "ACTIVITY_VALUES")
    _require(_is_decimal_string(obj["signed"]) and _is_decimal_string(obj["absolute"]), "ACTIVITY_DECIMALS")


def _validate_compression_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"variance", "z"}), "COMPRESSION_VALUES")
    _require(_is_decimal_string(obj["variance"]) and _is_decimal_string(obj["z"]), "COMPRESSION_DECIMALS")


def _validate_oi_lag(lag: object, expected_lag_ms: int) -> None:
    obj = _require_exact_dict(lag, OI_LAG_KEYS, "OI_LAG")
    _require(type(obj["lag_ms"]) is int and obj["lag_ms"] == expected_lag_ms, "OI_LAG_MS")
    status = obj["status"]
    _require(type(status) is str and status in OI_LAG_STATUSES, "OI_LAG_STATUS")
    _require(_is_timestamp(obj["start_ms"]) and _is_timestamp(obj["end_ms"]), "OI_LAG_BOUNDS")
    _require(obj["receipt_ms"] is None or _is_timestamp(obj["receipt_ms"]), "OI_LAG_RECEIPT")
    _require(obj["available_ms"] is None or _is_timestamp(obj["available_ms"]), "OI_LAG_AVAIL")
    _require(obj["age_ms"] is None or _is_nonneg_int(obj["age_ms"]), "OI_LAG_AGE")
    _require(obj["base_asset"] is None or (type(obj["base_asset"]) is str and obj["base_asset"] in BASE_ASSETS),
             "OI_LAG_BASE_ASSET")
    _require(obj["delta_base"] is None or _is_decimal_string(obj["delta_base"]), "OI_LAG_DELTA")
    if status == "OK":
        _require(
            obj["delta_base"] is not None
            and obj["base_asset"] is not None
            and obj["available_ms"] is not None
            and obj["age_ms"] is not None,
            "OI_LAG_OK_REQUIRED",
        )
    else:
        _require(obj["delta_base"] is None, "OI_LAG_NON_OK_DELTA")


def _validate_oi_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"lag5", "lag15"}), "OI_VALUES")
    _validate_oi_lag(obj["lag5"], 300_000)
    _validate_oi_lag(obj["lag15"], 900_000)


def _validate_funding_values(values: object) -> None:
    obj = _require_exact_dict(values, frozenset({"rate", "age_ms"}), "FUNDING_VALUES")
    _require(_is_decimal_string(obj["rate"]), "FUNDING_RATE")
    _require(_is_nonneg_int(obj["age_ms"]), "FUNDING_AGE")


_BLOCK_VALIDATORS = {
    "regime": _validate_regime_values,
    "vp7": lambda v: _validate_vp_values(v, 2016),
    "vp14": lambda v: _validate_vp_values(v, 4032),
    "pools": _validate_pools_values,
    "flow": _validate_flow_values,
    "activity": _validate_activity_values,
    "compression": _validate_compression_values,
    "funding": _validate_funding_values,
}


def validate_market_context(ctx: object, *, symbols=SYMBOLS) -> dict[str, Any]:
    """Validate an instance against $defs/MarketContextV1 in S6_SCHEMAS_AND_TEST_MATRIX.json."""
    obj = _require_exact_dict(ctx, MARKET_CONTEXT_KEYS, "MARKET_CONTEXT")
    _require(obj["schema_version"] == MARKET_CONTEXT_SCHEMA, "SCHEMA_VERSION")
    _require(obj["algorithm_version"] == ALGORITHM_VERSION, "ALGORITHM_VERSION")
    _require(type(obj["symbol"]) is str and obj["symbol"] in symbols, "SYMBOL")
    namespace = obj["namespace"]
    basis = obj["basis"]
    _require(type(namespace) is str and namespace in NAMESPACES, "NAMESPACE")
    _require(type(basis) is str and basis in BASES, "BASIS")
    if namespace == "LIVE_PUBLIC":
        _require(basis == "DURABLE_PUBLICATION", "LIVE_BASIS_MISMATCH")
    else:
        _require(basis in {"ARCHIVE_FINAL_BAR", "SYNTHETIC"}, "OFFLINE_BASIS_MISMATCH")
    _require(_is_timestamp(obj["as_of_ms"]) and _is_timestamp(obj["end_ms"]), "TIMESTAMPS")
    _require(obj["available_at_ms"] is None or _is_timestamp(obj["available_at_ms"]), "AVAILABLE_AT")
    _require(_is_digest(obj["source_sha"]), "SOURCE_SHA")
    _require(_is_nonneg_int(obj["generation"]), "GENERATION")
    _require(type(obj["context_status"]) is str and obj["context_status"] in CONTEXT_STATUSES, "CONTEXT_STATUS")
    _require(type(obj["context_reason"]) is str and obj["context_reason"] in CONTEXT_REASONS, "CONTEXT_REASON")
    _require(obj["descriptive_only"] is True, "DESCRIPTIVE_ONLY")

    coverage = _require_exact_dict(obj["candle_completeness"], frozenset(EXPECTED_COVERAGE), "COMPLETENESS")
    for frame, expected_count in EXPECTED_COVERAGE.items():
        cov = _require_exact_dict(coverage[frame], COVERAGE_KEYS, f"COVERAGE_{frame}")
        _require(type(cov["expected"]) is int and cov["expected"] == expected_count, f"COV_EXP_{frame}")
        _require(_is_nonneg_int(cov["observed"]), f"COV_OBS_{frame}")
        _require(cov["watermark_ms"] is None or _is_timestamp(cov["watermark_ms"]), f"COV_WM_{frame}")
        _require(type(cov["reason"]) is str, f"COV_REASON_{frame}")

    features = _require_exact_dict(obj["features"], frozenset(FEATURE_ORDER), "FEATURES")
    for name in FEATURE_ORDER:
        blk = _require_exact_dict(features[name], BLOCK_KEYS, f"BLOCK_{name}")
        _require(_is_timestamp(blk["event_ms"]), f"BLK_EVENT_{name}")
        _require(blk["basis"] == BLOCK_BASIS[name], f"BLK_BASIS_{name}")
        status = blk["status"]
        reason = blk["reason"]
        available_ms = blk["available_ms"]
        values = blk["values"]
        if name == "oi":
            _require(type(status) is str and status in OI_BLOCK_STATUSES, "BLK_STATUS_oi")
            _validate_oi_values(values)
            if status == "OK":
                _require(reason == "" and _is_timestamp(available_ms), "BLK_OK_oi")
            else:
                _require(type(reason) is str and len(reason) >= 1 and available_ms is None, "BLK_ERR_oi")
        else:
            _require(type(status) is str and status in FEATURE_STATUSES, f"BLK_STATUS_{name}")
            if status == "OK":
                _require(reason == "" and _is_timestamp(available_ms), f"BLK_OK_{name}")
                _BLOCK_VALIDATORS[name](values)
            else:
                _require(
                    type(reason) is str and len(reason) >= 1 and available_ms is None and values is None,
                    f"BLK_ERR_{name}",
                )
    return obj


def _validate_atr_extension(atr: object, ctx: dict[str, Any], *, symbols=SYMBOLS) -> dict[str, Any]:
    obj = _require_exact_dict(atr, ATR_EXTENSION_KEYS, "ATR_EXTENSION")
    _require(obj["schema"] == ATR_EXTENSION_SCHEMA, "ATR_EXT_SCHEMA")
    _require(type(obj["symbol"]) is str and obj["symbol"] in symbols and obj["symbol"] == ctx["symbol"], "ATR_EXT_SYMBOL")
    _require(obj["namespace"] == ctx["namespace"] and obj["basis"] == ctx["basis"], "ATR_EXT_LANE")
    _require(obj["as_of_ms"] == ctx["as_of_ms"] and obj["end_ms"] == ctx["end_ms"], "ATR_EXT_TIME")
    _require(obj["source_sha"] == ctx["source_sha"] and obj["generation"] == ctx["generation"], "ATR_EXT_SOURCE")
    frames = _require_exact_dict(obj["frames"], frozenset(ATR_FRAMES), "ATR_EXT_FRAMES")
    for frame in ATR_FRAMES:
        blk = _require_exact_dict(frames[frame], ATR_FRAME_KEYS, f"ATR_EXT_{frame}")
        _require(blk["frame"] == frame, f"ATR_EXT_FRAME_{frame}")
        _require(type(blk["period"]) is int and blk["period"] == ATR_PERIOD, f"ATR_EXT_PERIOD_{frame}")
        _require(blk["unit"] == ATR_UNIT, f"ATR_EXT_UNIT_{frame}")
        _require(blk["basis"] == "ESTIMATED_OHLCV_PROXY", f"ATR_EXT_BASIS_{frame}")
        _require(_is_timestamp(blk["event_ms"]) and blk["event_ms"] <= ctx["end_ms"] <= ctx["as_of_ms"], f"ATR_EXT_EVENT_{frame}")
        _require(_is_nonneg_int(blk["bar_count"]), f"ATR_EXT_BARS_{frame}")
        status = blk["status"]
        _require(type(status) is str and status in FEATURE_STATUSES, f"ATR_EXT_STATUS_{frame}")
        if status == "OK":
            _require(
                blk["reason"] == ""
                and _is_timestamp(blk["available_ms"])
                and blk["available_ms"] <= ctx["as_of_ms"]
                and blk["available_ms"] >= blk["event_ms"]
                and _is_decimal_string(blk["value"])
                and Decimal(blk["value"]) > 0,
                f"ATR_EXT_OK_{frame}",
            )
        else:
            _require(
                type(blk["reason"]) is str
                and len(blk["reason"]) >= 1
                and blk["available_ms"] is None
                and blk["value"] is None,
                f"ATR_EXT_ERR_{frame}",
            )
    return obj


def validate_context_extensions(extensions: object, ctx: dict[str, Any], *, symbols=SYMBOLS) -> dict[str, Any]:
    """Validate optional bounded sidecar extensions bound to a validated MarketContextV1."""
    _require(type(extensions) is dict and bool(extensions) and set(extensions) <= ALLOWED_EXTENSION_KEYS, "CONTEXT_EXTENSIONS")
    assert isinstance(extensions, dict)
    if "atr_v1" in extensions:
        _validate_atr_extension(extensions["atr_v1"], ctx, symbols=symbols)
    return extensions


def extract_verified_atr(response: object, *, frame: str = "4h") -> dict[str, Any] | None:
    """Return verified ATR frame metadata from a validated S6_CONTEXT_QUERY_V1 response, else None."""
    if type(response) is not dict or frame not in ATR_FRAMES:
        return None
    exts = response.get("context_extensions")
    if type(exts) is not dict:
        return None
    atr = exts.get("atr_v1")
    if type(atr) is not dict or atr.get("schema") != ATR_EXTENSION_SCHEMA:
        return None
    frames = atr.get("frames")
    if type(frames) is not dict:
        return None
    blk = frames.get(frame)
    if type(blk) is not dict or blk.get("status") != "OK":
        return None
    val = blk.get("value")
    if not _is_decimal_string(val) or Decimal(val) <= 0:
        return None
    return {
        "frame": frame,
        "period": blk["period"],
        "unit": blk["unit"],
        "value": val,
        "event_ms": blk["event_ms"],
        "available_ms": blk["available_ms"],
        "bar_count": blk["bar_count"],
        "source_sha": atr["source_sha"],
        "namespace": atr["namespace"],
        "basis": atr["basis"],
        "as_of_ms": atr["as_of_ms"],
        "end_ms": atr["end_ms"],
    }


def validate_envelope(envelope: object, *, symbols=SYMBOLS) -> dict[str, Any]:
    """Validate S6_CARD_CONTEXT_V1 sidecar envelope shape, MarketContextV1, and optional extensions."""
    _require(
        type(envelope) is dict
        and (envelope.keys() == ENVELOPE_KEYS or envelope.keys() == (ENVELOPE_KEYS | OPTIONAL_ENVELOPE_KEYS)),
        "ENVELOPE",
    )
    assert isinstance(envelope, dict)
    obj = envelope
    _require(obj["schema"] == ENVELOPE_SCHEMA, "ENVELOPE_SCHEMA")
    for digest_field in ("card_id", "card_sha", "context_sha"):
        _require(_is_digest(obj[digest_field]), f"ENVELOPE_{digest_field}")
    ctx = validate_market_context(obj["context"], symbols=symbols)
    if "extensions" in obj:
        _require(_is_digest(obj["extensions_sha"]), "ENVELOPE_extensions_sha")
        validate_context_extensions(obj["extensions"], ctx, symbols=symbols)
    return obj


def _card_source_as_of(card: dict[str, Any]) -> int | None:
    receipt = card.get("evaluation_receipt")
    if type(receipt) is not dict:
        return None
    stamp = receipt.get("source_published_venue_ms")
    return stamp if _is_positive_timestamp(stamp) else None


def _validate_context_binding(
    ctx: dict[str, Any],
    *,
    symbol: str,
    as_of_ms: int,
    card_lane: str,
) -> None:
    _require(ctx["symbol"] == symbol, "BINDING_SYMBOL")
    _require(ctx["as_of_ms"] == as_of_ms, "BINDING_AS_OF")
    _require(ctx["end_ms"] <= as_of_ms, "BINDING_END_FUTURE")
    if ctx["available_at_ms"] is not None:
        _require(ctx["available_at_ms"] <= as_of_ms, "BINDING_AVAIL_FUTURE")

    for cov in ctx["candle_completeness"].values():
        if cov["watermark_ms"] is not None:
            _require(cov["watermark_ms"] <= as_of_ms, "BINDING_WATERMARK_FUTURE")

    for blk in ctx["features"].values():
        _require(blk["event_ms"] <= as_of_ms, "BINDING_BLK_EVENT_FUTURE")
        if blk["available_ms"] is not None:
            _require(blk["available_ms"] <= as_of_ms, "BINDING_BLK_AVAIL_FUTURE")

    for lag in ctx["features"]["oi"]["values"].values():
        _require(lag["start_ms"] <= lag["end_ms"] <= as_of_ms, "BINDING_OI_LAG_FUTURE")
        if lag["available_ms"] is not None:
            _require(lag["available_ms"] <= as_of_ms, "BINDING_OI_AVAIL_FUTURE")

    if card_lane == "GENUINE":
        _require(
            ctx["namespace"] == "LIVE_PUBLIC" and ctx["basis"] == "DURABLE_PUBLICATION",
            "BINDING_GENUINE_LANE",
        )
    elif card_lane == "SYNTHETIC":
        _require(
            ctx["namespace"] == "RESEARCH_OFFLINE" and ctx["basis"] == "SYNTHETIC",
            "BINDING_SYNTHETIC_LANE",
        )
    else:
        raise ContextValidationError("BINDING_UNKNOWN_LANE")


def validate_query_response(
    response: object,
    *,
    card: dict[str, Any] | None = None,
    card_lane: str | None = None,
    symbols=SYMBOLS,
) -> dict[str, Any]:
    """Validate $defs/queryResponse (S6_CONTEXT_QUERY_V1) and optional card/lane bindings."""
    _require(
        type(response) is dict
        and (response.keys() == QUERY_RESPONSE_KEYS or response.keys() == (QUERY_RESPONSE_KEYS | {"context_extensions"})),
        "QUERY_RESPONSE",
    )
    assert isinstance(response, dict)
    obj = response
    _require(obj["schema"] == QUERY_RESPONSE_SCHEMA, "QUERY_SCHEMA")
    _require(_is_digest(obj["card_id"]), "QUERY_CARD_ID")
    _require(type(obj["symbol"]) is str and obj["symbol"] in symbols, "QUERY_SYMBOL")
    _require(obj["as_of_ms"] is None or _is_timestamp(obj["as_of_ms"]), "QUERY_AS_OF")
    _require(obj["account"] == "UNAVAILABLE", "QUERY_ACCOUNT")
    _require(type(obj["market_status"]) is str and obj["market_status"] in MARKET_STATUSES, "QUERY_MARKET_STATUS")
    reason = obj["reason"]
    _require(type(reason) is str and reason in QUERY_REASONS, "QUERY_REASON")
    if reason == "":
        _require(_is_timestamp(obj["as_of_ms"]), "QUERY_OK_AS_OF")
        ctx = validate_market_context(obj["context"], symbols=symbols)
        if "context_extensions" in obj:
            validate_context_extensions(obj["context_extensions"], ctx, symbols=symbols)
    else:
        _require(obj["context"] is None and "context_extensions" not in obj, "QUERY_ERR_CONTEXT")

    if card is not None:
        _require(obj["card_id"] == card.get("card_id"), "QUERY_CARD_MISMATCH")
        _require(obj["symbol"] == card.get("symbol"), "QUERY_SYMBOL_MISMATCH")
        _require(obj["market_status"] == card.get("market_status"), "QUERY_STATUS_MISMATCH")
        expected_as_of = _card_source_as_of(card)
        _require(obj["as_of_ms"] == expected_as_of, "QUERY_AS_OF_MISMATCH")
        if obj["context"] is not None:
            _require(expected_as_of is not None, "QUERY_UNVERIFIED_CARD_STAMP")
            assert expected_as_of is not None
            _require(card_lane in {"GENUINE", "SYNTHETIC"}, "QUERY_LANE_REQUIRED")
            assert card_lane is not None
            _validate_context_binding(
                obj["context"],
                symbol=card["symbol"],
                as_of_ms=expected_as_of,
                card_lane=card_lane,
            )
    return obj


def _open_nofollow_dir(name: str, *, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if dir_fd is None:
        return os.open(name, flags)
    return os.open(name, flags, dir_fd=dir_fd)


def _is_owner_private_dir(info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and (stat.S_IMODE(info.st_mode) & ~0o700) == 0
    )


def _is_owner_private_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and (stat.S_IMODE(info.st_mode) & ~0o600) == 0
        and info.st_nlink == 1
    )


def _open_state_dir_fd(state_dir: Path | str) -> int:
    raw_state = os.fspath(state_dir)
    if type(raw_state) is not str or not raw_state.startswith("/") or "\x00" in raw_state:
        raise OSError("non-canonical state path")
    path = Path(raw_state)
    if path.anchor != "/" or ".." in path.parts:
        raise OSError("path traversal rejected")
    fd = _open_nofollow_dir("/")
    try:
        for part in path.parts[1:]:
            next_fd = _open_nofollow_dir(part, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if not _is_owner_private_dir(os.fstat(fd)):
            raise OSError("state directory permissions or ownership invalid")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_sidecar_bytes(state_dir: Path | str, card_id: str) -> tuple[str | None, bytes | None]:
    """Read state/radar-v2/card-context/<card_id>.json read-only without creating/repairing anything."""
    try:
        state_fd = _open_state_dir_fd(state_dir)
    except OSError:
        return "SOURCE_UNAVAILABLE", None

    radar_fd = -1
    ctx_dir_fd = -1
    try:
        try:
            radar_fd = _open_nofollow_dir("radar-v2", dir_fd=state_fd)
        except FileNotFoundError:
            return "CONTEXT_ABSENT", None
        except OSError:
            return "SOURCE_UNAVAILABLE", None

        if not _is_owner_private_dir(os.fstat(radar_fd)):
            return "SOURCE_UNAVAILABLE", None

        try:
            ctx_dir_fd = _open_nofollow_dir("card-context", dir_fd=radar_fd)
        except FileNotFoundError:
            return "CONTEXT_ABSENT", None
        except OSError:
            return "SOURCE_UNAVAILABLE", None

        if not _is_owner_private_dir(os.fstat(ctx_dir_fd)):
            return "SOURCE_UNAVAILABLE", None

        try:
            file_fd = os.open(
                f"{card_id}.json",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=ctx_dir_fd,
            )
        except FileNotFoundError:
            return "CONTEXT_ABSENT", None
        except OSError:
            return "SOURCE_UNAVAILABLE", None

        with os.fdopen(file_fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not _is_owner_private_file(before):
                return "SOURCE_UNAVAILABLE", None
            if before.st_size > MAX_CONTEXT_BYTES:
                return "CONTEXT_INVALID", None
            raw = stream.read(MAX_CONTEXT_BYTES + 1)
            after = os.fstat(stream.fileno())
            if len(raw) > MAX_CONTEXT_BYTES:
                return "CONTEXT_INVALID", None
            if (
                len(raw) != before.st_size
                or after.st_ctime_ns != before.st_ctime_ns
                or after.st_mtime_ns != before.st_mtime_ns
                or after.st_nlink != 1
            ):
                return "SOURCE_UNAVAILABLE", None
            return None, raw
    except OSError:
        return "SOURCE_UNAVAILABLE", None
    finally:
        if ctx_dir_fd >= 0:
            os.close(ctx_dir_fd)
        if radar_fd >= 0:
            os.close(radar_fd)
        os.close(state_fd)


def read_card_context(state_dir: Path | str, card: dict[str, Any], *, card_lane: str, symbols=SYMBOLS) -> dict[str, Any]:
    """Read, validate, and bind stored S6 MarketContextV1 for a validated B2 card."""
    card_id = card.get("card_id")
    symbol = card.get("symbol")
    market_status = card.get("market_status")
    as_of_ms = _card_source_as_of(card)

    def response(
        reason: str,
        context: dict[str, Any] | None = None,
        extensions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": QUERY_RESPONSE_SCHEMA,
            "card_id": card_id,
            "symbol": symbol,
            "as_of_ms": as_of_ms,
            "account": "UNAVAILABLE",
            "market_status": market_status,
            "context": context,
            "reason": reason,
        }
        if extensions is not None:
            payload["context_extensions"] = extensions
        return payload

    if as_of_ms is None:
        return response("UNVERIFIED_BINDING")

    if (
        not _is_digest(card_id)
        or type(symbol) is not str
        or symbol not in symbols
        or type(market_status) is not str
        or market_status not in MARKET_STATUSES
        or card_lane not in {"GENUINE", "SYNTHETIC"}
    ):
        return response("CONTEXT_INVALID")

    assert type(card_id) is str and type(symbol) is str

    read_error, raw = _read_sidecar_bytes(state_dir, card_id)
    if read_error is not None:
        return response(read_error)
    assert raw is not None

    try:
        envelope = parse_strict_json(raw)
        validate_envelope(envelope, symbols=symbols)
        _require(envelope["card_id"] == card_id, "BINDING_CARD_ID")
        _require(
            hmac.compare_digest(envelope["card_sha"], canonical_sha256(card)),
            "BINDING_CARD_SHA",
        )
        _require(
            hmac.compare_digest(envelope["context_sha"], canonical_sha256(envelope["context"])),
            "BINDING_CONTEXT_SHA",
        )
        if "extensions" in envelope:
            _require(
                hmac.compare_digest(envelope["extensions_sha"], canonical_sha256(envelope["extensions"])),
                "BINDING_EXTENSIONS_SHA",
            )
        _validate_context_binding(
            envelope["context"],
            symbol=symbol,
            as_of_ms=as_of_ms,
            card_lane=card_lane,
        )
    except ContextValidationError:
        return response("CONTEXT_INVALID")

    return response("", envelope["context"], envelope.get("extensions"))
