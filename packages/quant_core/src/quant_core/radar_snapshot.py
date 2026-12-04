"""Offline S6 Radar V2 snapshot producer, publisher, and read-only receipt admission.

Strictly offline: zero network I/O, zero automatic publishing from evaluate/scan,
zero quant_agent_bridge or quant_research imports, zero mutation of operator
journals (decision.sqlite, market_evidence.sqlite, bridge_outbox.sqlite).
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_transport.clock import TIMING_MODEL
from quant_transport.http_entity import json_body
from quant_transport.routes import (
    FUNDING,
    is_symbol,
    SourceBlocked,
    require,
)

from . import admission, normalize, usd_m
from .plan_manifest import WARM_BARS
from .collector import (
    GENUINE,
    ORIGIN_FIXTURE,
    ORIGIN_GENUINE,
    ORIGIN_LOOPBACK,
    ORIGINS,
    PUBLICATION,
    QA,
    completed_end,
)
from .market_context import (
    ALGORITHM_VERSION,
    SCHEMA_VERSION,
    FundingPoint,
    OiPoint,
    RollingVpAccumulator,
    build_market_context,
)
from .market_context.context import build_causal_atr_extension
from .market_context.contracts import ATR_EXTENSION_SCHEMA, ATR_FRAMES, ATR_PERIOD, ATR_UNIT
from .model import CARD, SYNTHETIC, digest
from .rolling_cache import (
    BASES,
    CLOSE_GRACE_MS,
    FORBIDDEN_PATH_PARTS,
    FRAMES_MS,
    MAX_INT64,
    NAMESPACE_BASES,
    NAMESPACES,
    RETENTION_OPENS,
    CachedBar,
    RollingCache,
    SnapshotReader,
    WriteBar,
)

ENVELOPE_SCHEMA = "S6_CARD_CONTEXT_V1"
MAX_CONTEXT_BYTES = 131_072
FRAME_ORDER: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")
RADAR_ROOT_DIR = "radar-v2"
CARD_CONTEXT_DIR = "card-context"
ENVELOPE_KEYS = frozenset({"schema", "card_id", "card_sha", "context_sha", "context"})
OPTIONAL_ENVELOPE_KEYS = frozenset({"extensions", "extensions_sha"})
ALLOWED_EXTENSION_KEYS = frozenset({"atr_v1"})
EVIDENCE_ALLOWED_KEYS = frozenset(
    {
        "publication_sha",
        "observation_shas",
        "unit_certificate_shas",
        "unit_certificates",
        "basis",
    }
)
UNIT_CERT_ALLOWED_KEYS = frozenset(
    {
        "certificate_sha",
        "symbol",
        "unit",
        "base_asset",
        "base_per_contract",
        "valid_from_ms",
        "valid_to_ms",
        "available_ms",
        "lane",
    }
)
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class SnapshotError(ValueError):
    """Typed error raised on snapshot validation, admission, or publish conflict."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class AdmittedPublication:
    """Verified read-only snapshot of an RC2 durable publication for cache ingest."""

    symbol: str
    namespace: str
    basis: str
    origin: str
    scan_id: int
    publication_sha: str
    bar_cutoff_ms: int
    visible_ms: int
    tick: Decimal
    bars: tuple[WriteBar, ...]
    funding: tuple[FundingPoint, ...]
    funding_shas: tuple[str, ...]


def _require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise SnapshotError(code, detail)


def _is_int64(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= MAX_INT64


def _require_int64(value: object, name: str, *, minimum: int = 0) -> int:
    _require(_is_int64(value, minimum=minimum), "INVALID_INPUT", name)
    assert type(value) is int
    return value


def _require_sha256(value: object, name: str) -> str:
    _require(type(value) is str and _SHA256_RE.fullmatch(value) is not None, "INVALID_INPUT", name)
    assert type(value) is str
    return value


def _check_no_floats(value: object) -> None:
    if isinstance(value, float):
        raise SnapshotError("INVALID_INPUT", "binary float forbidden")
    if isinstance(value, dict):
        for k, v in value.items():
            if type(k) is not str:
                raise SnapshotError("INVALID_INPUT", "JSON keys must be str")
            _check_no_floats(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_no_floats(item)


def canonical_json_bytes(value: Any) -> bytes:
    """Encode a JSON-ready value canonically per S6 spec (UTF-8, sorted keys, no ASCII escape)."""
    _check_no_floats(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """Return lowercase 64-hex SHA-256 digest of canonical S6 JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _format_decimal_field(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, Decimal):
        raise SnapshotError("INVALID_INPUT", "Decimal required")
    return format(value, "f") if value.is_finite() else str(value)


def _serialize_ohlcv_bar(bar: CachedBar) -> dict[str, Any]:
    return {
        "symbol": bar.symbol,
        "frame": bar.frame,
        "open_ms": bar.open_ms,
        "close_ms": bar.close_ms,
        "available_ms": bar.available_ms,
        "open": format(bar.open, "f"),
        "high": format(bar.high, "f"),
        "low": format(bar.low, "f"),
        "close": format(bar.close, "f"),
        "volume": format(bar.volume, "f"),
        "quote_volume": _format_decimal_field(bar.quote_volume),
        "trade_count": bar.trade_count,
        "taker_buy_volume": _format_decimal_field(bar.taker_buy_volume),
        "taker_buy_quote_volume": _format_decimal_field(bar.taker_buy_quote_volume),
    }


def _serialize_oi_point(pt: OiPoint) -> dict[str, Any]:
    return {
        "symbol": pt.symbol,
        "event_ms": pt.event_ms,
        "available_ms": pt.available_ms,
        "receipt_ms": pt.receipt_ms,
        "quantity": _format_decimal_field(pt.quantity),
        "notional": _format_decimal_field(pt.notional),
        "unit": pt.unit,
        "base_asset": pt.base_asset,
        "base_per_contract": _format_decimal_field(pt.base_per_contract),
        "unit_evidence_sha": pt.unit_evidence_sha,
        "unit_available_ms": pt.unit_available_ms,
    }


def _serialize_funding_point(pt: FundingPoint) -> dict[str, Any]:
    return {
        "symbol": pt.symbol,
        "event_ms": pt.event_ms,
        "available_ms": pt.available_ms,
        "receipt_ms": pt.receipt_ms,
        "rate": _format_decimal_field(pt.rate),
    }


def _validate_card_binding(
    card: Mapping[str, Any],
    namespace: str,
    evidence: Mapping[str, Any],
) -> tuple[dict[str, Any], str, str, int, str]:
    """Validate immutable RC2 card metadata and lane consistency with cache namespace."""
    _require(isinstance(card, Mapping), "INVALID_INPUT", "card mapping required")
    card_dict = dict(card)
    _require(card_dict.get("schema") == CARD, "INVALID_CARD_SCHEMA")
    card_id = _require_sha256(card_dict.get("card_id"), "card_id")
    symbol = card_dict.get("symbol")
    _require(is_symbol(symbol), "INVALID_SYMBOL", str(symbol))

    receipt = card_dict.get("evaluation_receipt")
    _require(isinstance(receipt, Mapping), "UNVERIFIED_BINDING", "missing evaluation_receipt")
    as_of_ms = receipt.get("source_published_venue_ms")
    _require(_is_int64(as_of_ms, minimum=1), "UNVERIFIED_BINDING", "missing source_published_venue_ms")
    assert type(as_of_ms) is int

    card_ev = card_dict.get("evidence")
    requested_basis = evidence.get("basis")
    if namespace == "LIVE_PUBLIC":
        _require(
            card_ev == GENUINE
            and receipt.get("source_lane") == GENUINE
            and receipt.get("source_origin") == ORIGIN_GENUINE
            and _SHA256_RE.fullmatch(str(receipt.get("source_publication_sha256", ""))) is not None
            and _SHA256_RE.fullmatch(str(receipt.get("source_lineage", ""))) is not None
            and _is_int64(receipt.get("source_scan_id"), minimum=1),
            "CARD_LANE_MISMATCH",
            "LIVE_PUBLIC requires genuine PERSONAL_TRANSPORT_V3 card",
        )
        basis = "DURABLE_PUBLICATION"
        if requested_basis is not None:
            _require(requested_basis == basis, "BASIS_NAMESPACE_MISMATCH", str(requested_basis))
    else:
        _require(
            card_ev == SYNTHETIC and receipt.get("source_lane") in {None, SYNTHETIC},
            "CARD_LANE_MISMATCH",
            "RESEARCH_OFFLINE requires SYNTHETIC card",
        )
        basis = "SYNTHETIC" if requested_basis is None else str(requested_basis)
        _require(basis in NAMESPACE_BASES[namespace], "BASIS_NAMESPACE_MISMATCH", basis)

    return card_dict, card_id, symbol, as_of_ms, basis


def _resolve_end_ms(
    *,
    namespace: str,
    bar_cutoff_ms: int,
    as_of_ms: int,
    receipt: Mapping[str, Any],
) -> int:
    _require_int64(bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
    _require(bar_cutoff_ms <= as_of_ms, "INVALID_INPUT", "bar_cutoff_ms > as_of_ms")
    width_5m = FRAMES_MS["5m"]
    if namespace == "LIVE_PUBLIC":
        receipt_cutoff = receipt.get("bar_cutoff_venue_ms")
        if receipt_cutoff is not None:
            _require(receipt_cutoff == bar_cutoff_ms, "BAR_CUTOFF_MISMATCH")
        _require(bar_cutoff_ms >= CLOSE_GRACE_MS + width_5m, "INVALID_INPUT", "bar_cutoff_ms too early")
        end_ms = completed_end("5m", bar_cutoff_ms)
    else:
        end_ms = (bar_cutoff_ms // width_5m) * width_5m
    _require(end_ms >= width_5m and end_ms <= as_of_ms, "INVALID_INPUT", "invalid end_ms")
    return end_ms


def _verify_and_filter_derivatives(
    *,
    symbol: str,
    namespace: str,
    end_ms: int,
    as_of_ms: int,
    oi: Sequence[OiPoint],
    funding: Sequence[FundingPoint],
    evidence: Mapping[str, Any],
) -> tuple[tuple[OiPoint, ...], tuple[FundingPoint, ...], tuple[str, ...], tuple[str, ...]]:
    """Causally filter OI/funding at T, bind observation_shas, and verify unit certs at T."""
    _require(
        not isinstance(oi, (str, bytes)) and not isinstance(funding, (str, bytes)),
        "INVALID_INPUT",
        "oi and funding must be sequences",
    )
    oi_list = list(oi)
    funding_list = list(funding)
    for pt in oi_list:
        _require(isinstance(pt, OiPoint), "INVALID_INPUT", "OiPoint required")
        _require(pt.symbol == symbol, "INVALID_INPUT", "oi symbol mismatch")
        _require_int64(pt.event_ms, "oi.event_ms")
        _require_int64(pt.available_ms, "oi.available_ms")
    for pt in funding_list:
        _require(isinstance(pt, FundingPoint), "INVALID_INPUT", "FundingPoint required")
        _require(pt.symbol == symbol, "INVALID_INPUT", "funding symbol mismatch")
        _require_int64(pt.event_ms, "funding.event_ms")
        _require_int64(pt.available_ms, "funding.available_ms")

    raw_obs = evidence.get("observation_shas", ())
    _require(not isinstance(raw_obs, (str, bytes)) and isinstance(raw_obs, Sequence), "INVALID_EVIDENCE", "observation_shas")
    obs_shas = tuple(_require_sha256(item, "observation_shas") for item in raw_obs)
    total_deriv = len(oi_list) + len(funding_list)
    if total_deriv == 0:
        _require(len(obs_shas) == 0, "INVALID_EVIDENCE", "unexpected observation_shas")
    else:
        _require(len(obs_shas) == total_deriv, "INVALID_EVIDENCE", "observation_shas count mismatch")

    oi_shas_in = obs_shas[: len(oi_list)]
    funding_shas_in = obs_shas[len(oi_list) :]

    # Structured unit certificates (optional) + allowlisted digests (optional).
    structured_certs: dict[str, Mapping[str, Any]] | None = None
    if "unit_certificates" in evidence and evidence["unit_certificates"] is not None:
        raw_certs = evidence["unit_certificates"]
        _require(
            not isinstance(raw_certs, (str, bytes)) and isinstance(raw_certs, Sequence),
            "INVALID_EVIDENCE",
            "unit_certificates",
        )
        structured_certs = {}
        for cert in raw_certs:
            _require(isinstance(cert, Mapping), "INVALID_EVIDENCE", "unit_certificate mapping")
            _require(set(cert) <= UNIT_CERT_ALLOWED_KEYS, "INVALID_EVIDENCE", "unknown unit_certificate key")
            c_sha = _require_sha256(cert.get("certificate_sha"), "certificate_sha")
            c_avail = _require_int64(cert.get("available_ms"), "certificate.available_ms")
            c_from = _require_int64(cert.get("valid_from_ms"), "certificate.valid_from_ms")
            c_to = _require_int64(cert.get("valid_to_ms"), "certificate.valid_to_ms")
            _require(c_from <= c_to, "INVALID_EVIDENCE", "certificate validity range")
            c_lane = cert.get("lane", namespace)
            # Private/offline fixture certificates can never qualify LIVE_PUBLIC units.
            if namespace == "LIVE_PUBLIC" and c_lane != "LIVE_PUBLIC":
                continue
            if c_avail <= as_of_ms and cert.get("symbol") == symbol:
                structured_certs[c_sha] = cert

    explicit_cert_shas: set[str] | None = None
    if "unit_certificate_shas" in evidence and evidence["unit_certificate_shas"] is not None:
        raw_c_shas = evidence["unit_certificate_shas"]
        _require(
            not isinstance(raw_c_shas, (str, bytes)) and isinstance(raw_c_shas, Sequence),
            "INVALID_EVIDENCE",
            "unit_certificate_shas",
        )
        explicit_cert_shas = {_require_sha256(item, "unit_certificate_shas") for item in raw_c_shas}

    hour_ms = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    expected_base = symbol.removesuffix("USDT")
    verified_cert_shas: set[str] = set()

    observable_oi_pairs: list[tuple[OiPoint, str]] = []
    for pt, sha in zip(oi_list, oi_shas_in, strict=True):
        if pt.available_ms > as_of_ms or pt.event_ms > hour_ms:
            continue
        sanitized = pt
        if pt.unit in ("BASE", "CONTRACT"):
            cert_valid = False
            cert_sha = pt.unit_evidence_sha
            cert_avail = pt.unit_available_ms
            if (
                type(cert_sha) is str
                and _SHA256_RE.fullmatch(cert_sha) is not None
                and _is_int64(cert_avail)
                and cert_avail <= as_of_ms
                and pt.base_asset == expected_base
            ):
                assert type(cert_avail) is int
                if structured_certs is not None:
                    cert = structured_certs.get(cert_sha)
                    if (
                        cert is not None
                        and cert.get("unit") == pt.unit
                        and cert.get("base_asset") == expected_base
                        and cert.get("available_ms") == cert_avail
                        and int(cert["valid_from_ms"]) <= pt.event_ms <= int(cert["valid_to_ms"])
                        and (
                            pt.unit == "BASE"
                            and (pt.base_per_contract is None or pt.base_per_contract == Decimal(1))
                            and (cert.get("base_per_contract") in (None, Decimal(1)))
                            or (
                                pt.unit == "CONTRACT"
                                and isinstance(pt.base_per_contract, Decimal)
                                and pt.base_per_contract > 0
                                and cert.get("base_per_contract") == pt.base_per_contract
                            )
                        )
                    ):
                        cert_valid = True
                elif explicit_cert_shas is None or cert_sha in explicit_cert_shas:
                    cert_valid = True

            if cert_valid:
                assert cert_sha is not None
                verified_cert_shas.add(cert_sha)
            else:
                # Adapter supplies UNKNOWN on failed or future-dated unit verification
                # so later certificates cannot leak into an earlier as-of digest.
                sanitized = OiPoint(
                    symbol=pt.symbol,
                    event_ms=pt.event_ms,
                    available_ms=pt.available_ms,
                    receipt_ms=pt.receipt_ms,
                    quantity=pt.quantity,
                    notional=pt.notional,
                    unit="UNKNOWN",
                    base_asset=None,
                    base_per_contract=None,
                    unit_evidence_sha=None,
                    unit_available_ms=None,
                )
        elif pt.unit_available_ms is not None and pt.unit_available_ms > as_of_ms:
            sanitized = OiPoint(
                symbol=pt.symbol,
                event_ms=pt.event_ms,
                available_ms=pt.available_ms,
                receipt_ms=pt.receipt_ms,
                quantity=pt.quantity,
                notional=pt.notional,
                unit="UNKNOWN",
                base_asset=None,
                base_per_contract=None,
                unit_evidence_sha=None,
                unit_available_ms=None,
            )
        observable_oi_pairs.append((sanitized, sha))

    observable_funding_pairs: list[tuple[FundingPoint, str]] = []
    for pt, sha in zip(funding_list, funding_shas_in, strict=True):
        if pt.event_ms > end_ms or pt.available_ms > as_of_ms:
            continue
        if pt.receipt_ms is not None and pt.receipt_ms > as_of_ms:
            continue
        observable_funding_pairs.append((pt, sha))

    observable_oi_pairs.sort(key=lambda pair: pair[0].event_ms)
    observable_funding_pairs.sort(key=lambda pair: pair[0].event_ms)

    oi_out = tuple(pt for pt, _ in observable_oi_pairs)
    funding_out = tuple(pt for pt, _ in observable_funding_pairs)
    obs_shas_out = tuple(
        [sha for _, sha in observable_oi_pairs] + [sha for _, sha in observable_funding_pairs]
    )
    cert_shas_out = tuple(sorted(verified_cert_shas))
    return oi_out, funding_out, obs_shas_out, cert_shas_out


def _read_longest_contiguous_suffix(
    reader: SnapshotReader,
    *,
    symbol: str,
    frame: str,
    frame_end: int,
    max_count: int,
    as_of_ms: int,
) -> tuple[tuple[CachedBar, ...], int]:
    """Find longest OK contiguous suffix ending at frame_end via bounded binary search."""
    width = FRAMES_MS[frame]
    probe_one = reader.window(symbol, frame, end_ms=frame_end, count=1, as_of_ms=as_of_ms)
    max_gen = probe_one.generation
    if probe_one.status != "OK":
        return (), max_gen

    lo = 1
    best_bars = probe_one.bars
    hi = max_count - 1
    if hi < 1:
        return best_bars, max_gen

    missing_spans = reader.missing(symbol, frame, end_ms=frame_end, count=max_count, as_of_ms=as_of_ms)
    if missing_spans:
        hi = min(hi, (frame_end - missing_spans[-1][1]) // width)
    if hi <= 1:
        return best_bars, max_gen

    # Fast-path probe at hi (exact hit in 1 read for clean warm-up without interior conflicts).
    probe_hi = reader.window(symbol, frame, end_ms=frame_end, count=hi, as_of_ms=as_of_ms)
    max_gen = max(max_gen, probe_hi.generation)
    if probe_hi.status == "OK":
        return probe_hi.bars, max_gen

    hi -= 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        probe = reader.window(symbol, frame, end_ms=frame_end, count=mid, as_of_ms=as_of_ms)
        max_gen = max(max_gen, probe.generation)
        if probe.status == "OK":
            lo = mid
            best_bars = probe.bars
        else:
            hi = mid - 1
    return best_bars, max_gen


def build_snapshot(
    cache: RollingCache,
    *,
    card: Mapping[str, Any],
    bar_cutoff_ms: int,
    tick: Decimal,
    oi: Sequence[OiPoint] = (),
    funding: Sequence[FundingPoint] = (),
    evidence: Mapping[str, Any],
    accumulator: RollingVpAccumulator | None = None,
) -> dict[str, Any]:
    """Build an offline S6_CARD_CONTEXT_V1 envelope from one consistent RollingCache snapshot."""
    _require(isinstance(cache, RollingCache), "INVALID_INPUT", "RollingCache required")
    _require(isinstance(evidence, Mapping), "INVALID_EVIDENCE", "evidence mapping required")
    unknown_ev = set(evidence) - EVIDENCE_ALLOWED_KEYS
    _require(not unknown_ev, "INVALID_EVIDENCE", f"unknown evidence keys: {sorted(unknown_ev)}")

    namespace = cache.namespace
    _require(namespace in NAMESPACES, "INVALID_NAMESPACE", namespace)
    card_dict, card_id, symbol, as_of_ms, basis = _validate_card_binding(card, namespace, evidence)
    receipt = card_dict["evaluation_receipt"]

    publication_sha = _require_sha256(evidence.get("publication_sha"), "evidence.publication_sha")
    if namespace == "LIVE_PUBLIC":
        _require(
            hmac.compare_digest(publication_sha, receipt["source_publication_sha256"]),
            "PUBLICATION_DIGEST_MISMATCH",
        )

    _require(isinstance(tick, Decimal) and tick.is_finite() and tick > 0, "INVALID_INPUT", "positive Decimal tick required")
    end_ms = _resolve_end_ms(
        namespace=namespace,
        bar_cutoff_ms=bar_cutoff_ms,
        as_of_ms=as_of_ms,
        receipt=receipt,
    )

    oi_obs, funding_obs, obs_shas, unit_cert_shas = _verify_and_filter_derivatives(
        symbol=symbol,
        namespace=namespace,
        end_ms=end_ms,
        as_of_ms=as_of_ms,
        oi=oi,
        funding=funding,
        evidence=evidence,
    )

    bars_by_frame: dict[str, tuple[CachedBar, ...]] = {}
    issues: dict[str, str] = {}
    bar_versions: dict[str, list[list[Any]]] = {}
    generation = 0

    with cache.snapshot() as reader:
        for frame in FRAME_ORDER:
            width = FRAMES_MS[frame]
            expected = RETENTION_OPENS[frame]
            frame_end = (end_ms // width) * width
            if frame_end < width:
                bars_by_frame[frame] = ()
                issues[frame] = f"FEATURE_WARMUP:{frame}"
                bar_versions[frame] = []
                continue

            max_count = min(expected, frame_end // width)
            full_win = reader.window(
                symbol, frame, end_ms=frame_end, count=max_count, as_of_ms=as_of_ms
            )
            refs = reader.version_refs(
                symbol, frame, end_ms=frame_end, count=max_count, as_of_ms=as_of_ms
            )
            generation = max(generation, full_win.generation)
            bar_versions[frame] = [list(ref) for ref in refs]

            if full_win.status == "OK":
                bars_by_frame[frame] = full_win.bars
                if max_count < expected:
                    issues[frame] = f"FEATURE_WARMUP:{frame}"
            else:
                issues[frame] = full_win.reason
                suffix, sub_gen = _read_longest_contiguous_suffix(
                    reader,
                    symbol=symbol,
                    frame=frame,
                    frame_end=frame_end,
                    max_count=max_count,
                    as_of_ms=as_of_ms,
                )
                generation = max(generation, sub_gen)
                bars_by_frame[frame] = suffix

    source_payload = {
        "algorithm_version": ALGORITHM_VERSION,
        "symbol": symbol,
        "namespace": namespace,
        "basis": basis,
        "end_ms": end_ms,
        "as_of_ms": as_of_ms,
        "generation": generation,
        "bars": {
            frame: [_serialize_ohlcv_bar(bar) for bar in bars_by_frame[frame]]
            for frame in FRAME_ORDER
        },
        "issues": issues,
        "tick": format(tick, "f"),
        "oi": [_serialize_oi_point(pt) for pt in oi_obs],
        "funding": [_serialize_funding_point(pt) for pt in funding_obs],
        "evidence": {
            "publication_sha": publication_sha,
            "bar_versions": bar_versions,
            "observation_shas": list(obs_shas),
            "unit_certificate_shas": list(unit_cert_shas),
        },
    }
    source_sha = canonical_sha256(source_payload)

    context = build_market_context(
        symbol=symbol,
        symbols=(symbol,),
        namespace=namespace,
        basis=basis,
        as_of_ms=as_of_ms,
        end_ms=end_ms,
        source_sha=source_sha,
        generation=generation,
        bars=bars_by_frame,
        issues=issues,
        tick=tick,
        oi=oi_obs,
        funding=funding_obs,
        accumulator=accumulator,
    )
    atr_ext = build_causal_atr_extension(
        symbol=symbol,
        symbols=(symbol,),
        namespace=namespace,
        basis=basis,
        as_of_ms=as_of_ms,
        end_ms=end_ms,
        source_sha=source_sha,
        generation=generation,
        bars=bars_by_frame,
        issues=issues,
    )
    extensions: dict[str, Any] = {"atr_v1": atr_ext}

    envelope: dict[str, Any] = {
        "schema": ENVELOPE_SCHEMA,
        "card_id": card_id,
        "card_sha": canonical_sha256(card_dict),
        "context_sha": canonical_sha256(context),
        "context": context,
        "extensions_sha": canonical_sha256(extensions),
        "extensions": extensions,
    }
    encoded = canonical_json_bytes(envelope)
    _require(len(encoded) <= MAX_CONTEXT_BYTES, "ENVELOPE_TOO_LARGE", str(len(encoded)))
    return envelope


def _validate_envelope_extensions(extensions: object, ctx: Mapping[str, Any]) -> None:
    _require(isinstance(extensions, Mapping), "INVALID_ENVELOPE", "extensions mapping required")
    ext_keys = set(extensions)
    _require(bool(ext_keys) and ext_keys <= ALLOWED_EXTENSION_KEYS, "INVALID_ENVELOPE", "unknown extension key")
    if "atr_v1" in extensions:
        atr = extensions["atr_v1"]
        _require(isinstance(atr, Mapping), "INVALID_ENVELOPE", "atr_v1 mapping required")
        _require(
            atr.get("schema") == ATR_EXTENSION_SCHEMA
            and atr.get("symbol") == ctx.get("symbol")
            and atr.get("namespace") == ctx.get("namespace")
            and atr.get("basis") == ctx.get("basis")
            and atr.get("as_of_ms") == ctx.get("as_of_ms")
            and atr.get("end_ms") == ctx.get("end_ms")
            and atr.get("source_sha") == ctx.get("source_sha")
            and atr.get("generation") == ctx.get("generation"),
            "INVALID_ENVELOPE",
            "atr_v1 binding mismatch",
        )
        frames = atr.get("frames")
        _require(isinstance(frames, Mapping) and set(frames) == set(ATR_FRAMES), "INVALID_ENVELOPE", "atr_v1 frames")
        as_of_ms = ctx.get("as_of_ms")
        end_ms = ctx.get("end_ms")
        for frame in ATR_FRAMES:
            blk = frames[frame]
            _require(isinstance(blk, Mapping), "INVALID_ENVELOPE", f"atr_v1.{frame}")
            _require(
                blk.get("frame") == frame
                and blk.get("period") == ATR_PERIOD
                and blk.get("unit") == ATR_UNIT
                and blk.get("basis") == "ESTIMATED_OHLCV_PROXY"
                and _is_int64(blk.get("event_ms"))
                and _is_int64(blk.get("bar_count"))
                and blk["event_ms"] <= end_ms <= as_of_ms,
                "INVALID_ENVELOPE",
                f"atr_v1.{frame} metadata",
            )
            if blk.get("status") == "OK":
                _require(
                    blk.get("reason") == ""
                    and _is_int64(blk.get("available_ms"))
                    and blk["available_ms"] <= as_of_ms
                    and type(blk.get("value")) is str
                    and Decimal(blk["value"]) > 0,
                    "INVALID_ENVELOPE",
                    f"atr_v1.{frame} OK value",
                )
            else:
                _require(
                    type(blk.get("reason")) is str
                    and bool(blk["reason"])
                    and blk.get("available_ms") is None
                    and blk.get("value") is None,
                    "INVALID_ENVELOPE",
                    f"atr_v1.{frame} non-OK",
                )


def _validate_envelope_for_publish(envelope: Mapping[str, Any]) -> tuple[str, bytes]:
    _require(isinstance(envelope, Mapping), "INVALID_ENVELOPE", "mapping required")
    env_dict = dict(envelope)
    env_keys = set(env_dict)
    _require(
        env_keys == ENVELOPE_KEYS or env_keys == (ENVELOPE_KEYS | OPTIONAL_ENVELOPE_KEYS),
        "INVALID_ENVELOPE",
        "exact envelope keys required",
    )
    _require(env_dict["schema"] == ENVELOPE_SCHEMA, "INVALID_ENVELOPE", "schema mismatch")
    card_id = _require_sha256(env_dict["card_id"], "card_id")
    _require_sha256(env_dict["card_sha"], "card_sha")
    context_sha = _require_sha256(env_dict["context_sha"], "context_sha")
    ctx = env_dict["context"]
    _require(isinstance(ctx, Mapping), "INVALID_ENVELOPE", "context mapping required")
    ctx_dict = dict(ctx)
    _require(ctx_dict.get("schema_version") == SCHEMA_VERSION, "INVALID_ENVELOPE", "context schema_version")
    _require(ctx_dict.get("algorithm_version") == ALGORITHM_VERSION, "INVALID_ENVELOPE", "context algorithm_version")
    _require(ctx_dict.get("descriptive_only") is True, "INVALID_ENVELOPE", "descriptive_only must be True")
    _require(
        is_symbol(ctx_dict.get("symbol"))
        and ctx_dict.get("namespace") in NAMESPACES
        and ctx_dict.get("basis") in BASES,
        "INVALID_ENVELOPE",
        "context identity invalid",
    )
    computed_ctx_sha = canonical_sha256(ctx_dict)
    _require(hmac.compare_digest(context_sha, computed_ctx_sha), "INVALID_ENVELOPE", "context_sha mismatch")
    if "extensions" in env_dict:
        ext_sha = _require_sha256(env_dict["extensions_sha"], "extensions_sha")
        _validate_envelope_extensions(env_dict["extensions"], ctx_dict)
        _require(
            hmac.compare_digest(ext_sha, canonical_sha256(env_dict["extensions"])),
            "INVALID_ENVELOPE",
            "extensions_sha mismatch",
        )

    payload = canonical_json_bytes(env_dict)
    _require(len(payload) <= MAX_CONTEXT_BYTES, "ENVELOPE_TOO_LARGE", str(len(payload)))
    return card_id, payload


def _validate_publish_state_path(state: Path) -> Path:
    _require(os.name == "posix", "UNSUPPORTED_PLATFORM_ACL")
    _require(isinstance(state, Path), "INVALID_STATE_PATH", "Path required")
    raw = str(state)
    _require(
        state.is_absolute()
        and "\x00" not in raw
        and ".." not in state.parts
        and state.as_posix() == raw
        and len(state.parts) >= 2,
        "INVALID_STATE_PATH",
        raw,
    )
    for part in state.parts:
        if part in FORBIDDEN_PATH_PARTS or part.casefold().replace("-", "_").startswith("final_holdout"):
            raise SnapshotError("FORBIDDEN_STATE_PATH", part)
    default_op = Path(os.path.expanduser("~")) / ".quant-v080"
    if state == default_op or state.is_relative_to(default_op):
        raise SnapshotError("FORBIDDEN_STATE_PATH", ".quant-v080")
    return state


def _check_owner_private_dir(info: os.stat_result) -> None:
    _require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and (stat.S_IMODE(info.st_mode) & ~0o700) == 0,
        "INSECURE_DIRECTORY_PERMISSIONS",
    )


def _check_owner_private_file(info: os.stat_result) -> None:
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and (stat.S_IMODE(info.st_mode) & ~0o600) == 0
        and info.st_nlink == 1,
        "INSECURE_FILE_PERMISSIONS",
    )


def _check_no_git_marker(dir_fd: int) -> None:
    try:
        os.stat(".git", dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise SnapshotError("FORBIDDEN_GIT_CHECKOUT")


def _map_os_error(exc: OSError, dir_fd: int | None = None, name: str | None = None) -> SnapshotError:
    if exc.errno == errno.ELOOP:
        return SnapshotError("SYMLINK_REJECTED", name or "")
    if exc.errno == errno.ENOTDIR and dir_fd is not None and name is not None:
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return SnapshotError("SYMLINK_REJECTED", name)
        except OSError:
            pass
    return SnapshotError("STATE_IO_ERROR", exc.strerror or type(exc).__name__)


@contextmanager
def _open_dir_chain(target: Path) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for child in target.parts[1:]:
            _check_no_git_marker(fd)
            try:
                next_fd = os.open(child, flags, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise _map_os_error(exc, fd, child) from exc
            os.close(fd)
            fd = next_fd
        _check_no_git_marker(fd)
        yield fd
    finally:
        os.close(fd)


def _open_or_create_private_subdir(parent_fd: int, name: str) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        raise _map_os_error(exc, parent_fd, name) from exc

    try:
        sub_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        raise _map_os_error(exc, parent_fd, name) from exc
    try:
        _check_no_git_marker(sub_fd)
        _check_owner_private_dir(os.fstat(sub_fd))
    except BaseException:
        os.close(sub_fd)
        raise
    if created:
        os.fsync(parent_fd)
    return sub_fd


def _reconcile_abandoned_temp(ctx_dir_fd: int, card_id: str, final_name: str, expected_payload: bytes) -> None:
    """Complete cleanup of an abandoned temp hard-linked to final_name after a crash."""
    try:
        final_info = os.stat(final_name, dir_fd=ctx_dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(final_info.st_mode) or final_info.st_uid != os.geteuid() or final_info.st_nlink <= 1:
        return

    prefix = f".{card_id}."
    try:
        names = os.listdir(ctx_dir_fd)
    except OSError:
        return
    unlinked = False
    for name in names:
        if not (name.startswith(prefix) and name.endswith(".tmp")):
            continue
        try:
            tmp_info = os.stat(name, dir_fd=ctx_dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (tmp_info.st_dev, tmp_info.st_ino) != (final_info.st_dev, final_info.st_ino):
            continue
        # Verify bytes before exposing single-link final file.
        try:
            tmp_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=ctx_dir_fd)
        except OSError:
            continue
        with os.fdopen(tmp_fd, "rb") as stream:
            raw = stream.read(MAX_CONTEXT_BYTES + 1)
        if hmac.compare_digest(raw, expected_payload):
            try:
                os.unlink(name, dir_fd=ctx_dir_fd)
                unlinked = True
            except FileNotFoundError:
                pass
    if unlinked:
        os.fsync(ctx_dir_fd)


def _read_existing_sidecar(ctx_dir_fd: int, final_name: str) -> bytes:
    try:
        fd = os.open(final_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=ctx_dir_fd)
    except OSError as exc:
        raise _map_os_error(exc, ctx_dir_fd, final_name) from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _check_owner_private_file(info)
        raw = stream.read(MAX_CONTEXT_BYTES + 1)
    return raw


def publish_snapshot(state: Path, envelope: Mapping[str, Any]) -> Path:
    """Atomically install an S6_CARD_CONTEXT_V1 sidecar under state/radar-v2/card-context/.

    Uses fsynced private temp (0o600) + exclusive non-clobber hard-link + temp unlink +
    parent fsync. Equal-digest retry is idempotent; differing content raises
    SnapshotError("BINDING_CONFLICT") without modifying the existing sidecar.
    """
    state_dir = _validate_publish_state_path(state)
    card_id, payload = _validate_envelope_for_publish(envelope)
    final_name = f"{card_id}.json"

    with _open_dir_chain(state_dir) as state_fd:
        _check_owner_private_dir(os.fstat(state_fd))
        radar_fd = _open_or_create_private_subdir(state_fd, RADAR_ROOT_DIR)
        try:
            ctx_dir_fd = _open_or_create_private_subdir(radar_fd, CARD_CONTEXT_DIR)
        finally:
            os.close(radar_fd)

        try:
            _reconcile_abandoned_temp(ctx_dir_fd, card_id, final_name, payload)

            tmp_name = f".{card_id}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=ctx_dir_fd,
            )
            tmp_created = True
            try:
                try:
                    view = memoryview(payload)
                    written = 0
                    while written < len(view):
                        written += os.write(tmp_fd, view[written:])
                    os.fsync(tmp_fd)
                finally:
                    os.close(tmp_fd)

                try:
                    os.link(tmp_name, final_name, src_dir_fd=ctx_dir_fd, dst_dir_fd=ctx_dir_fd)
                except FileExistsError:
                    os.unlink(tmp_name, dir_fd=ctx_dir_fd)
                    tmp_created = False
                    existing = _read_existing_sidecar(ctx_dir_fd, final_name)
                    if len(existing) <= MAX_CONTEXT_BYTES and hmac.compare_digest(
                        hashlib.sha256(existing).digest(), hashlib.sha256(payload).digest()
                    ):
                        return state_dir / RADAR_ROOT_DIR / CARD_CONTEXT_DIR / final_name
                    raise SnapshotError(
                        "BINDING_CONFLICT",
                        f"existing sidecar for {card_id} has differing content",
                    ) from None

                os.unlink(tmp_name, dir_fd=ctx_dir_fd)
                tmp_created = False
                os.fsync(ctx_dir_fd)
            finally:
                if tmp_created:
                    try:
                        os.unlink(tmp_name, dir_fd=ctx_dir_fd)
                    except OSError:
                        pass
        finally:
            os.close(ctx_dir_fd)

    return state_dir / RADAR_ROOT_DIR / CARD_CONTEXT_DIR / final_name


def prune_card_context(
    state: Path, *, now_ms: int, max_age_ms: int = 7 * 86_400_000,
    max_files: int = 2048, max_bytes: int = 64 * 1024 * 1024,
) -> int:
    """Prune oldest finalized sidecars by age, count and bytes under the scan lock."""
    _require(all(type(value) is int and value > 0
                 for value in (now_ms, max_age_ms, max_files, max_bytes)), "INVALID_CONTEXT_RETENTION")
    directory = _validate_publish_state_path(state) / RADAR_ROOT_DIR / CARD_CONTEXT_DIR
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(_open_dir_chain(directory))
        except FileNotFoundError:
            return 0
        _check_owner_private_dir(os.fstat(fd))
        rows = []
        for name in os.listdir(fd):
            if not name.endswith(".json") or not _SHA256_RE.fullmatch(name[:-5]):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                rows.append((info.st_mtime_ns, name, info.st_size))
        kept = total = removed = 0
        floor_ns = (now_ms - max_age_ms) * 1_000_000
        for mtime_ns, name, size in sorted(rows, reverse=True):
            if mtime_ns > floor_ns and kept < max_files and total + size <= max_bytes:
                kept += 1
                total += size
                continue
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                continue
            removed += 1
        if removed:
            os.fsync(fd)
        return removed


def admit_publication_bars(
    evidence_db: Path,
    symbol: str,
    *,
    namespace: str,
    scan: int | None = None,
    as_of_ms: int | None = None,
    expected_origin: str | None = None,
    for_collection_cache: bool = False,
) -> AdmittedPublication:
    """Read-only admission of verified RC2 durable publication klines (+ settled funding).

    Reproduces RC2 CausalAdapter verification, rechecks raw receipt SHA-256 bytes and
    normalized row hashes directly from the read-only SQLite evidence ledger, preserves
    full base and taker volumes, and enforces strict LIVE_PUBLIC vs RESEARCH_OFFLINE
    lane isolation. The collection cache may retain more verified bars than the
    legacy radar window, within its existing retention. Never writes the ledger.
    """
    _require(is_symbol(symbol), "INVALID_SYMBOL", str(symbol))
    _require(type(namespace) is str and namespace in NAMESPACES, "INVALID_NAMESPACE", str(namespace))
    _require(isinstance(evidence_db, Path), "INVALID_INPUT", "Path required")

    try:
        with admission.read_store(evidence_db) as db:
            row = admission.publication_row(db, scan, as_of_ms)
            _require(row is not None, "NO_DURABLE_PUBLICATION_AS_OF")
            assert row is not None

            payload_bytes = row["payload"].encode("utf-8")
            publication = json_body(payload_bytes)
            origin = row["origin"]
            lane = ORIGINS.get(origin)
            require(
                lane is not None
                and publication["origin"] == origin
                and publication["lane"] == lane,
                "ORIGIN_BINDING",
            )
            require(
                hashlib.sha256(payload_bytes).hexdigest() == row["sha256"]
                and publication["schema"] == PUBLICATION
                and publication["evidence_class"] == "PERSONAL_PUBLIC_MARKET"
                and publication["stage"] == row["stage"]
                and publication["run_id"] == row["run_id"]
                and publication["scope_sha256"] == row["scope_sha"]
                and publication["scan"] == row["scan"],
                "PUBLICATION_DIGEST_OR_BINDING",
            )
            _require(row["stage"] != "S2_CANARY", "CANARY_NOT_EVALUATED")
            if expected_origin is not None:
                _require(origin == expected_origin, "ORIGIN_MISMATCH", origin)

            if namespace == "LIVE_PUBLIC":
                _require(
                    origin == ORIGIN_GENUINE and lane == GENUINE,
                    "LANE_ISOLATION_VIOLATION",
                    f"LIVE_PUBLIC rejects origin={origin}",
                )
                basis = "DURABLE_PUBLICATION"
            else:
                _require(
                    origin in (ORIGIN_FIXTURE, ORIGIN_LOOPBACK) and lane == QA,
                    "LANE_ISOLATION_VIOLATION",
                    f"RESEARCH_OFFLINE rejects origin={origin}",
                )
                basis = "SYNTHETIC"

            first, closing, receipts, cutoff, visible, markets, _ = admission.rebuild_publication(db, row, publication)
            _require(symbol in markets, "UNQUALIFIED_SYMBOL", symbol)

            resolution = first.reconcile(closing, TIMING_MODEL)
            _, context = markets[symbol]
            tick = Decimal(context["instrument"]["values"]["filters"]["PRICE_FILTER"]["tickSize"])

            # Load raw receipt bytes directly from debits to re-verify SHA-256 & row hashes.
            raw_by_id = {
                int(drow["id"]): drow["raw"]
                for drow in db.execute("SELECT id, raw FROM debits WHERE scan=?", (row["scan"],)).fetchall()
            }

            kline_receipts = {
                frame: rows
                for (sym, frame), rows in admission.kline_receipts(receipts).items()
                if sym == symbol
            }
            write_bars: list[WriteBar] = []
            for frame in FRAME_ORDER:
                count = RETENTION_OPENS[frame] if for_collection_cache else WARM_BARS
                floor = completed_end(frame, cutoff) - count * FRAMES_MS[frame]
                for rcpt in kline_receipts.get(frame, ()):
                    raw_bytes = raw_by_id[rcpt.seq]
                    _require(
                        isinstance(raw_bytes, bytes)
                        and hmac.compare_digest(hashlib.sha256(raw_bytes).hexdigest(), rcpt.body_sha),
                        "RAW_RECEIPT_DIGEST_MISMATCH",
                        f"{symbol}:{frame}",
                    )
                    parsed_body = json_body(raw_bytes)
                    candle_pairs = normalize.candles(rcpt.request, parsed_body)
                    proj = resolution.projected(rcpt.received, TIMING_MODEL)
                    proj.check_width(TIMING_MODEL)
                    for (candle, row_sha), raw_row in zip(candle_pairs, parsed_body, strict=True):
                        _require(hmac.compare_digest(row_sha, digest(raw_row)), "ROW_SHA_MISMATCH", frame)
                        if candle.open_ms < floor:
                            continue
                        if namespace == "LIVE_PUBLIC":
                            receipt_ms: int | None = proj.upper_ms
                            available_ms = max(candle.end_ms_exclusive, proj.upper_ms, visible)
                        else:
                            receipt_ms = None
                            available_ms = candle.end_ms_exclusive
                        write_bars.append(
                            WriteBar(
                                symbol=symbol,
                                frame=frame,
                                open_ms=candle.open_ms,
                                close_ms=candle.end_ms_exclusive,
                                available_ms=available_ms,
                                open=candle.open,
                                high=candle.high,
                                low=candle.low,
                                close=candle.close,
                                volume=candle.base_volume,
                                quote_volume=candle.quote_volume,
                                trade_count=candle.trade_count,
                                taker_buy_volume=candle.taker_base_volume,
                                taker_buy_quote_volume=candle.taker_quote_volume,
                                basis=basis,
                                receipt_ms=receipt_ms,
                                source_sha=rcpt.body_sha,
                                row_sha=row_sha,
                            )
                        )

            funding_points: list[FundingPoint] = []
            funding_shas: list[str] = []
            funding_rcpt = next(
                (r for r in receipts if r.request.route == FUNDING and r.request.params.get("symbol") == symbol),
                None,
            )
            if funding_rcpt is not None:
                raw_f = raw_by_id[funding_rcpt.seq]
                _require(
                    isinstance(raw_f, bytes)
                    and hmac.compare_digest(hashlib.sha256(raw_f).hexdigest(), funding_rcpt.body_sha),
                    "RAW_RECEIPT_DIGEST_MISMATCH",
                    f"{symbol}:funding",
                )
                f_proj = resolution.projected(funding_rcpt.received, TIMING_MODEL)
                f_proj.check_width(TIMING_MODEL)
                _, f_data = normalize.observation(funding_rcpt.request, json_body(raw_f), symbol)
                for frow in f_data["rows"]:
                    event_ms = int(frow["source_ms"])
                    if namespace == "LIVE_PUBLIC":
                        f_rcpt_ms: int | None = f_proj.upper_ms
                        f_avail_ms = max(event_ms, f_proj.upper_ms, visible)
                    else:
                        f_rcpt_ms = None
                        f_avail_ms = event_ms
                    funding_points.append(
                        FundingPoint(
                            symbol=symbol,
                            event_ms=event_ms,
                            available_ms=f_avail_ms,
                            receipt_ms=f_rcpt_ms,
                            rate=frow["fundingRate"],
                        )
                    )
                    funding_shas.append(funding_rcpt.body_sha)

            return AdmittedPublication(
                symbol=symbol,
                namespace=namespace,
                basis=basis,
                origin=origin,
                scan_id=int(row["scan"]),
                publication_sha=str(row["sha256"]),
                bar_cutoff_ms=cutoff,
                visible_ms=visible,
                tick=tick,
                bars=tuple(write_bars),
                funding=tuple(funding_points),
                funding_shas=tuple(funding_shas),
            )
    except SnapshotError:
        raise
    except (SourceBlocked, ValueError, TypeError, KeyError, OSError) as exc:
        raise SnapshotError("ADMISSION_FAILED", str(exc)) from exc


def admit_offline_kline_rows(
    *,
    symbol: str,
    frame: str,
    raw_source_bytes: bytes,
    expected_source_sha: str,
    basis: str,
    discovery_ms: int | None = None,
) -> tuple[WriteBar, ...]:
    """Verify pinned offline/archive raw kline JSON bytes before constructing WriteBars.

    Strictly restricted to RESEARCH_OFFLINE bases (ARCHIVE_FINAL_BAR, SYNTHETIC).
    Never marks arbitrary raw JSON as LIVE_PUBLIC / DURABLE_PUBLICATION.
    """
    _require(is_symbol(symbol), "INVALID_SYMBOL", str(symbol))
    _require(type(frame) is str and frame in FRAMES_MS, "INVALID_FRAME", str(frame))
    _require(
        type(basis) is str and basis in NAMESPACE_BASES["RESEARCH_OFFLINE"],
        "OFFLINE_BASIS_REQUIRED",
        str(basis),
    )
    _require(isinstance(raw_source_bytes, bytes), "INVALID_INPUT", "raw_source_bytes must be bytes")
    expected_sha = _require_sha256(expected_source_sha, "expected_source_sha")
    actual_sha = hashlib.sha256(raw_source_bytes).hexdigest()
    _require(hmac.compare_digest(actual_sha, expected_sha), "SOURCE_DIGEST_MISMATCH")
    if discovery_ms is not None:
        _require_int64(discovery_ms, "discovery_ms")

    try:
        raw_rows = json_body(raw_source_bytes)
        _require(isinstance(raw_rows, list) and len(raw_rows) > 0, "EMPTY_KLINE_SOURCE")
        first_open = raw_rows[0][0]
        last_open = raw_rows[-1][0]
        _require(_is_int64(first_open) and _is_int64(last_open), "INVALID_KLINE_OPEN")
        candles = usd_m.candles(raw_rows, frame, first_open, last_open)
    except SnapshotError:
        raise
    except (SourceBlocked, ValueError, TypeError, IndexError) as exc:
        raise SnapshotError("OFFLINE_ROW_INVALID", str(exc)) from exc

    bars: list[WriteBar] = []
    for candle, raw_row in zip(candles, raw_rows, strict=True):
        row_sha = digest(raw_row)
        available_ms = (
            candle.end_ms_exclusive
            if discovery_ms is None
            else max(candle.end_ms_exclusive, discovery_ms)
        )
        bars.append(
            WriteBar(
                symbol=symbol,
                frame=frame,
                open_ms=candle.open_ms,
                close_ms=candle.end_ms_exclusive,
                available_ms=available_ms,
                open=candle.open,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.base_volume,
                quote_volume=candle.quote_volume,
                trade_count=candle.trade_count,
                taker_buy_volume=candle.taker_base_volume,
                taker_buy_quote_volume=candle.taker_quote_volume,
                basis=basis,
                receipt_ms=None,
                source_sha=actual_sha,
                row_sha=row_sha,
            )
        )
    return tuple(bars)
