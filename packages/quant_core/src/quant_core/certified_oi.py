"""Strict Core OI evidence contract and projection into the existing live mask."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from hashlib import sha256
from types import SimpleNamespace
import json
import re

from quant_transport.clock import TIMING_MODEL
from quant_transport.routes import HOST, OI_HISTORY, Request

from .market_context.contracts import DIGEST_RE, SYMBOL_BASE_ASSET, OiPoint, exact
from .market_context.orderflow_proxy import evaluate_oi_mask
from .radar_snapshot import canonical_json_bytes, canonical_sha256
from .strategy_contracts import StrategyContractError

PROVENANCE = "OI_PROVENANCE_UNVERIFIED"
WINDOW = "OI_WINDOW_GAP_OR_CONFLICT"
VISIBILITY = "OI_NOT_VISIBLE_OR_STALE"
UNIT = "OI_UNIT_UNCERTIFIED"
PRICE_VOLUME = "OI_PRICE_VOLUME_UNVERIFIED"
DIAGNOSTICS = frozenset((PROVENANCE, WINDOW, VISIBILITY, UNIT, PRICE_VOLUME))
STEP = 300_000
H4 = 48 * STEP
ORIGINS = {
    "OFFLINE_FIXTURE_V2": "SYNTHETIC_QA_ONLY",
    "LOOPBACK_HTTPS_QA_V2": "SYNTHETIC_QA_ONLY",
    "PERSONAL_TRANSPORT_V3": "PERSONAL_PUBLIC_MARKET",
}
_NUM = re.compile(r"[0-9]{1,36}(?:\.[0-9]{1,24})?")


def check(condition, code=PROVENANCE):
    if not condition:
        raise StrategyContractError(code)


def fields(value, required, code=PROVENANCE, *, optional=()):
    check(type(value) is dict and set(required.split()) <= value.keys()
          and value.keys() <= set(required.split()).union(optional), code)
    return value


def integer(value, code=PROVENANCE, *, minimum=1):
    check(type(value) is int and minimum <= value < 2**63, code)
    return value


def digest_field(value):
    check(type(value) is str and DIGEST_RE.fullmatch(value))
    return value


def number(value, code, *, zero=False):
    check(type(value) is str and _NUM.fullmatch(value), code)
    result = Decimal(value)
    check(zero or result > 0, code)
    return result


def decimal_text(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def strict_json(raw, code=PROVENANCE):
    def pairs(items):
        result = {}
        for key, value in items:
            check(key not in result, code)
            result[key] = value
        return result

    def invalid(_):
        raise StrategyContractError(code)

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                          parse_float=invalid, parse_constant=invalid)
    except StrategyContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise StrategyContractError(code) from exc


def grid(trigger_ms):
    return range(trigger_ms - 13 * STEP, trigger_ms, STEP)


def route(symbol, cutoff_ms):
    return Request(OI_HISTORY, {
        "symbol": symbol, "period": "5m", "limit": 5,
        "startTime": cutoff_ms - 5 * STEP, "endTime": cutoff_ms,
    }).data()


@dataclass(frozen=True, slots=True)
class OiCertificationPolicy:
    """Trust is supplied out of band by pinning a Controller-attested manifest."""

    manifest: bytes
    sha256: str

    def __post_init__(self):
        self.body()

    def body(self):
        digest_field(self.sha256)
        check(type(self.manifest) is bytes)
        value = fields(strict_json(self.manifest),
                       "schema origin evidence_lane timestamp_mapping_id effective_from_ms "
                       "controller_manifest_ref mapping_source mapping_source_sha256 units")
        check(canonical_sha256(value) == self.sha256 and value["schema"] == "OiCertificationPolicyV1"
              and type(value["origin"]) is str and ORIGINS.get(value["origin"]) == value["evidence_lane"]
              and value["evidence_lane"] in ORIGINS.values()
              and value["timestamp_mapping_id"] in ("EXCLUSIVE_CLOSE_V1", "PERIOD_OPEN_V1")
              and type(value["controller_manifest_ref"]) is str and bool(value["controller_manifest_ref"])
              and type(value["mapping_source"]) is str and bool(value["mapping_source"])
              and sha256(value["mapping_source"].encode()).hexdigest() == value["mapping_source_sha256"])
        integer(value["effective_from_ms"])
        check(type(value["units"]) is dict and value["units"].keys() <= SYMBOL_BASE_ASSET.keys(), UNIT)
        return value


def verify_unit(policy, symbol, start, end, cycle):
    units = policy["units"]
    unit = fields(units.get(symbol), "instrument_id base_asset quote_asset product_type host route wire_field "
                  "effective_from_ms effective_to_ms unit_available_ms source source_version source_sha256 "
                  "controller_manifest_ref unit base_per_contract", UNIT)
    check(unit["instrument_id"] == symbol and unit["base_asset"] == SYMBOL_BASE_ASSET[symbol]
          and unit["quote_asset"] == "USDT" and unit["product_type"] == "PERPETUAL"
          and unit["host"] == HOST and unit["route"] == OI_HISTORY and unit["wire_field"] == "sumOpenInterest"
          and unit["controller_manifest_ref"] == policy["controller_manifest_ref"]
          and type(unit["source"]) is str and bool(unit["source"])
          and type(unit["source_version"]) is str and bool(unit["source_version"])
          and sha256(unit["source"].encode()).hexdigest() == unit["source_sha256"]
          and integer(unit["effective_from_ms"], UNIT) <= start <= end < integer(unit["effective_to_ms"], UNIT),
          UNIT)
    kind = unit["unit"]
    check(kind == "CONTRACT" or (kind == "BASE" and unit["base_per_contract"] is None), UNIT)
    if kind == "CONTRACT":
        number(unit["base_per_contract"], UNIT)
    check(integer(unit["unit_available_ms"], UNIT) <= cycle, VISIBILITY)
    return unit


def normalized(wire, unit):
    count = number(wire, WINDOW)
    if unit["unit"] == "BASE":
        return count
    with localcontext() as ctx:
        ctx.prec = 120
        return count * number(unit["base_per_contract"], UNIT)


def wire_rows(raw, request, mapping):
    params = request["params"]
    rows = strict_json(raw, WINDOW)
    check(type(rows) is list and 0 < len(rows) <= 5, WINDOW)
    previous = 0
    for pos, wire in enumerate(rows):
        fields(wire, "symbol timestamp sumOpenInterest", WINDOW, optional=("sumOpenInterestValue",))
        check(wire["symbol"] == params["symbol"])
        stamp = integer(wire["timestamp"], WINDOW)
        check(stamp % STEP == 0 and params["startTime"] <= stamp <= params["endTime"], WINDOW)
        close = stamp + (STEP if mapping == "PERIOD_OPEN_V1" else 0)
        check(close > previous, WINDOW)
        previous = close
        number(wire["sumOpenInterest"], WINDOW)
        if "sumOpenInterestValue" in wire:
            number(wire["sumOpenInterestValue"], WINDOW, zero=True)
        yield pos, close, wire


@dataclass(frozen=True, slots=True)
class CertifiedOiSeriesV1:
    """Immutable canonical series. Receipt evidence must also be replayed from the ledger."""

    encoded: bytes

    @classmethod
    def seal(cls, body):
        return cls(canonical_json_bytes({**body, "series_sha256": canonical_sha256(body)}))

    @property
    def series_sha256(self):
        return digest_field(strict_json(self.encoded)["series_sha256"])

    def verify(self, policy, *, symbol, origin, lane, trigger_ms, cutoff_ms, cycle_ms, exposure_ms):
        envelope = fields(strict_json(self.encoded), "schema policy_sha256 venue market evidence_lane origin "
                          "symbol period_ms route timestamp_mapping_id trigger_close_ms window_start_ms "
                          "window_end_ms lag_ms bar_cutoff_ms rows series_sha256")
        series_sha = digest_field(envelope.pop("series_sha256"))
        check(canonical_sha256(envelope) == series_sha)
        trust = policy.body()
        check(envelope["schema"] == "CertifiedOiSeriesV1" and envelope["policy_sha256"] == policy.sha256
              and envelope["symbol"] == symbol and symbol in SYMBOL_BASE_ASSET
              and envelope["venue"] == "BINANCE" and envelope["market"] == "USD_M_PERPETUAL"
              and envelope["origin"] == origin == trust["origin"]
              and envelope["evidence_lane"] == lane == trust["evidence_lane"]
              and envelope["timestamp_mapping_id"] == trust["timestamp_mapping_id"]
              and envelope["route"] == OI_HISTORY and envelope["period_ms"] == envelope["lag_ms"] == STEP)
        expected = grid(integer(trigger_ms))
        check(trigger_ms % H4 == 0 and expected.start > 0
              and integer(envelope["trigger_close_ms"]) == trigger_ms <= integer(cutoff_ms)
              == integer(envelope["bar_cutoff_ms"]) <= integer(cycle_ms)
              and trust["effective_from_ms"] <= expected.start, WINDOW)
        check(integer(envelope["window_start_ms"], WINDOW) == expected.start
              and integer(envelope["window_end_ms"], WINDOW) == expected[-1], WINDOW)
        check(integer(exposure_ms, VISIBILITY) <= cycle_ms and cycle_ms < trigger_ms + STEP, VISIBILITY)
        unit = verify_unit(trust, symbol, expected.start, expected[-1], cycle_ms)
        unit_sha = canonical_sha256(unit)
        rows = envelope["rows"]
        check(type(rows) is list and len(rows) == len(expected), WINDOW)
        points = []
        for row, close in zip(rows, expected, strict=True):
            fields(row, "wire_timestamp_ms close_ms open_ms final sum_open_interest sum_open_interest_value "
                   "quantity_base raw_row_sha256 unit_evidence_sha256 receipt available_ms")
            stamp = integer(row["wire_timestamp_ms"], WINDOW)
            check(stamp + (STEP if trust["timestamp_mapping_id"] == "PERIOD_OPEN_V1" else 0) == close
                  and integer(row["close_ms"], WINDOW) == close
                  and integer(row["open_ms"], WINDOW) == close - STEP, WINDOW)
            check(row["final"] is True)
            wire = {"symbol": symbol, "timestamp": stamp, "sumOpenInterest": row["sum_open_interest"]}
            notional = row["sum_open_interest_value"]
            if notional is not None:
                number(notional, WINDOW, zero=True)
                wire["sumOpenInterestValue"] = notional
            check(digest_field(row["raw_row_sha256"]) == canonical_sha256(wire))
            check(row["unit_evidence_sha256"] == unit_sha, UNIT)
            quantity = normalized(row["sum_open_interest"], unit)
            check(row["quantity_base"] == decimal_text(quantity), UNIT)
            ref = fields(row["receipt"], "source_scan_id receipt_id request http_status tls_sha256 raw_response_sha256 "
                         "row_position sent received send_venue_lower_ms receipt_ms raw_evidence_visible_venue_upper_ms "
                         "clock_receipt_ids clock_receipt_sha256")
            for name in ("source_scan_id", "receipt_id"):
                integer(ref[name])
            check(type(ref["http_status"]) is int and ref["http_status"] == 200
                  and integer(ref["row_position"], minimum=0) < 5)
            digest_field(ref["tls_sha256"])
            digest_field(ref["raw_response_sha256"])
            ids, hashes = ref["clock_receipt_ids"], ref["clock_receipt_sha256"]
            check(type(ids) is list and len(ids) == 2 and integer(ids[0]) < ref["receipt_id"] < integer(ids[1])
                  and type(hashes) is list and len(hashes) == 2)
            for value in hashes:
                digest_field(value)
            request = fields(ref["request"], "method host port route params")
            params = fields(request["params"], "symbol period limit startTime endTime")
            cutoff = integer(params["endTime"])
            check(integer(params["limit"]) == 5 and integer(params["startTime"]) <= stamp <= cutoff
                  and request == route(symbol, cutoff))
            for name in ("sent", "received"):
                sample = fields(ref[name], "wall_ms mono_ms", VISIBILITY)
                integer(sample["wall_ms"], VISIBILITY)
                integer(sample["mono_ms"], VISIBILITY, minimum=0)
            sent, received = ref["sent"], ref["received"]
            check(0 <= received["mono_ms"] - sent["mono_ms"] <= TIMING_MODEL.request_timeout_ms
                  and abs(received["wall_ms"] - sent["wall_ms"] - received["mono_ms"] + sent["mono_ms"]) <= TIMING_MODEL.max_wall_step_ms,
                  VISIBILITY)
            send = integer(ref["send_venue_lower_ms"], VISIBILITY)
            receipt_ms = integer(ref["receipt_ms"], VISIBILITY)
            visible = integer(ref["raw_evidence_visible_venue_upper_ms"], VISIBILITY)
            check(close + STEP <= send, PROVENANCE)
            check(send <= receipt_ms <= visible <= exposure_ms, VISIBILITY)
            available = max(close + STEP, receipt_ms, visible, unit["unit_available_ms"])
            check(integer(row["available_ms"], VISIBILITY) == available <= cycle_ms, VISIBILITY)
            points.append(OiPoint(symbol, close, available, receipt_ms, quantity, None, "BASE",
                                  SYMBOL_BASE_ASSET[symbol], None, unit_sha, unit["unit_available_ms"]))
        return series_sha, tuple(points)


def price_bar_refs(bars, *, trigger_ms, cycle_ms):
    """Verify and bind the exact twelve finalized 5m price/volume intervals."""
    expected = grid(trigger_ms)[:-1]
    selected = [bar for bar in bars if expected.start <= getattr(bar, "open_ms", -1) < expected.stop]
    check(tuple(bar.open_ms for bar in selected) == tuple(expected), PRICE_VOLUME)
    result = []
    for bar in selected:
        source = getattr(bar, "source", None)
        check(isinstance(source, Mapping), PRICE_VOLUME)
        close = getattr(bar, "close_ms", getattr(bar, "end_ms", None))
        available = getattr(bar, "available_ms", source.get("source_available_venue_ms"))
        check(source.get("finality") == "COMPLETE" and getattr(bar, "finalized", True) is True
              and getattr(bar, "is_final", True) is True and close == bar.open_ms + STEP
              and type(available) is int and close <= available <= cycle_ms
              and source.get("source_available_venue_ms") == available, PRICE_VOLUME)
        for name in ("source_row_sha256", "raw_sha256"):
            check(type(source.get(name)) is str and DIGEST_RE.fullmatch(source[name]), PRICE_VOLUME)
        prices = [bar.open, bar.high, bar.low, bar.close, bar.volume]
        check(all(type(value) is Decimal and value.is_finite() for value in prices)
              and 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
              and bar.volume >= 0, PRICE_VOLUME)
        result.append({"open_ms": bar.open_ms, "close_ms": close, "available_ms": available,
                       "final": True, "ohlcv_sha256": canonical_sha256(list(map(decimal_text, prices))),
                       "receipt_id": integer(source.get("receipt_id"), PRICE_VOLUME),
                       "raw_sha256": source["raw_sha256"], "row_sha256": source["source_row_sha256"]})
    return result


@exact
def matched_oi(symbol, points, bars, *, trigger_ms, cycle_ms, direction, published_refs=None):
    refs = price_bar_refs(bars, trigger_ms=trigger_ms, cycle_ms=cycle_ms)
    if published_refs is not None:
        check(refs == published_refs, PRICE_VOLUME)
    matched_opens = {ref["open_ms"]: ref["available_ms"] for ref in refs}
    matched = [bar for bar in bars if bar.open_ms in matched_opens]
    mask = evaluate_oi_mask(
        symbol=symbol, namespace="LIVE_PUBLIC", lag_ms=STEP, hour_ms=trigger_ms, as_of_ms=cycle_ms,
        observed_oi=points, m5_by_open={
            bar.open_ms: SimpleNamespace(available_ms=matched_opens[bar.open_ms], volume=bar.volume)
            for bar in matched
        },
    )
    check(mask["status"] == "OK", {
        "NOT_VISIBLE": VISIBILITY, "STALE": VISIBILITY, "UNIT_UNKNOWN": UNIT,
    }.get(mask["status"], PRICE_VOLUME))
    delta = Decimal(mask["delta_base"])
    move = matched[-1].close - matched[0].open
    if delta < Decimal("0.02") * points[0].quantity or (move if direction == "LONG" else -move) <= 0:
        return None, refs
    return delta, refs
