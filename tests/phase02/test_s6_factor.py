"""F04 (activity & compression), F05 (OI & funding), input validation, and JSON Schema tests."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quant_core.market_context import (
    ALGORITHM_VERSION,
    COMPRESSION_PROXY_ID,
    COMPRESSION_STAGE7_DISTINCTION,
    SCHEMA_VERSION,
    FundingPoint,
    OiPoint,
    RollingVpAccumulator,
    build_market_context,
    compute_rolling_vp,
)
from quant_core.market_context.contracts import (
    DAY_MS,
    FEATURE_ORDER,
    FRAMES_MS,
    FUNDING_MAX_AGE_MS,
    HOUR_MS,
    canonical_json,
)

NOW = 1_000 * DAY_MS
SYMBOL = "BTCUSDT"
TICK = Decimal("0.01")
SOURCE_SHA = "d" * 64
CERT_SHA = "e" * 64
SCHEMA_PATH = Path("/root/workspace/project/quant-qrkp/s6-design/S6_SCHEMAS_AND_TEST_MATRIX.json")


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    trade_count: int | None = None
    taker_buy_volume: Decimal | None = None
    taker_buy_quote_volume: Decimal | None = None


def make_bar(
    frame: str,
    end_ms: int,
    low: int | str | Decimal = 98,
    high: int | str | Decimal = 103,
    close: int | str | Decimal = 100,
    *,
    opened: int | str | Decimal | None = None,
    volume: int | str | Decimal = 100,
    taker: int | str | Decimal | None = 60,
    symbol: str = SYMBOL,
    available_ms: int | None = None,
) -> Bar:
    width = FRAMES_MS[frame]
    return Bar(
        symbol=symbol,
        frame=frame,
        open_ms=end_ms - width,
        close_ms=end_ms,
        available_ms=end_ms if available_ms is None else available_ms,
        open=Decimal(str(close if opened is None else opened)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=Decimal(str(volume)),
        taker_buy_volume=None if taker is None else Decimal(str(taker)),
    )


def make_series(frame: str, count: int, end_ms: int = NOW, **kwargs) -> tuple[Bar, ...]:
    width = FRAMES_MS[frame]
    return tuple(
        make_bar(frame, end_ms - (count - idx - 1) * width, **kwargs) for idx in range(count)
    )


def make_base_bars(end_ms: int = NOW, *, symbol: str = SYMBOL) -> dict[str, tuple[Bar, ...]]:
    day = tuple(
        make_bar("1d", b.close_ms, 82 + 3 * i, 102 + 3 * i, 92 + 3 * i, symbol=symbol)
        for i, b in enumerate(make_series("1d", 45, end_ms=(end_ms // FRAMES_MS["1d"]) * FRAMES_MS["1d"], symbol=symbol))
    )
    h4 = tuple(
        make_bar(
            "4h",
            b.close_ms,
            102 - (4 if i % 12 == 8 else 0),
            128 + (5 if i % 12 == 4 else 0),
            112,
            symbol=symbol,
        )
        for i, b in enumerate(make_series("4h", 90, end_ms=(end_ms // FRAMES_MS["4h"]) * FRAMES_MS["4h"], symbol=symbol))
    )
    h1 = make_series("1h", 168, end_ms=(end_ms // HOUR_MS) * HOUR_MS, low=100, high=118, close=111, symbol=symbol)
    m15 = make_series("15m", 96, end_ms=(end_ms // FRAMES_MS["15m"]) * FRAMES_MS["15m"], low=100, high=118, close=111, symbol=symbol)
    m5 = tuple(
        make_bar(
            "5m",
            b.close_ms,
            low=98,
            high=103,
            close=100,
            volume=100,
            taker=20 + (i % 7) * 10,
            symbol=symbol,
        )
        for i, b in enumerate(make_series("5m", 4032, end_ms=end_ms, symbol=symbol))
    )
    return {"1d": day, "4h": h4, "1h": h1, "15m": m15, "5m": m5}


def make_verified_oi(
    hour_ms: int,
    lag_ms: int,
    *,
    symbol: str = SYMBOL,
    base_asset: str | None = "BTC",
    unit: str = "BASE",
    base_per_contract: Decimal | None = None,
    step_delta: Decimal = Decimal(5),
    start_qty: Decimal = Decimal(1000),
    cert_sha: str | None = CERT_SHA,
    unit_avail_ms: int | None = None,
    receipt_offset_ms: int = 0,
    include_receipt: bool = True,
) -> list[OiPoint]:
    step = FRAMES_MS["5m"]
    end_ms = hour_ms - lag_ms
    start_ms = end_ms - HOUR_MS
    u_avail = start_ms if unit_avail_ms is None else unit_avail_ms
    out: list[OiPoint] = []
    for k in range(13):
        ev = start_ms + k * step
        avail = ev + lag_ms
        rec = avail + receipt_offset_ms if include_receipt else None
        out.append(
            OiPoint(
                symbol=symbol,
                event_ms=ev,
                available_ms=avail,
                receipt_ms=rec,
                quantity=start_qty + step_delta * k,
                notional=Decimal(50_000),
                unit=unit,
                base_asset=base_asset,
                base_per_contract=base_per_contract,
                unit_evidence_sha=cert_sha,
                unit_available_ms=u_avail,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Self-contained JSON Schema Draft 2020-12 validator for MarketContextV1
# ---------------------------------------------------------------------------
def _validate_schema(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str = "$") -> None:
    if "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/$defs/")
        target = root["$defs"][ref.split("/")[-1]]
        _validate_schema(instance, target, root, path)

    if "allOf" in schema:
        for sub in schema["allOf"]:
            _validate_schema(instance, sub, root, path)

    if "anyOf" in schema:
        errors = []
        for sub in schema["anyOf"]:
            try:
                _validate_schema(instance, sub, root, path)
                break
            except AssertionError as exc:
                errors.append(str(exc))
        else:
            raise AssertionError(f"{path}: failed all anyOf branches: {errors}")

    if "if" in schema:
        matched = True
        try:
            _validate_schema(instance, schema["if"], root, path)
        except AssertionError:
            matched = False
        if matched and "then" in schema:
            _validate_schema(instance, schema["then"], root, path)
        elif not matched and "else" in schema:
            _validate_schema(instance, schema["else"], root, path)

    if "const" in schema:
        expected = schema["const"]
        assert instance == expected and type(instance) is type(expected), (
            f"{path}: expected const {expected!r}, got {instance!r}"
        )

    if "enum" in schema:
        assert any(instance == opt and type(instance) is type(opt) for opt in schema["enum"]), (
            f"{path}: {instance!r} not in enum {schema['enum']!r}"
        )

    if "type" in schema:
        t = schema["type"]
        if t == "object":
            assert isinstance(instance, dict), f"{path}: expected object"
        elif t == "array":
            assert isinstance(instance, list), f"{path}: expected array"
        elif t == "string":
            assert isinstance(instance, str), f"{path}: expected string"
        elif t == "integer":
            assert type(instance) is int, f"{path}: expected int, got {type(instance)}"
        elif t == "boolean":
            assert type(instance) is bool, f"{path}: expected bool"
        elif t == "null":
            assert instance is None, f"{path}: expected null, got {instance!r}"

    if isinstance(instance, str):
        if "minLength" in schema:
            assert len(instance) >= schema["minLength"], f"{path}: string too short"
        if "pattern" in schema:
            assert re.search(schema["pattern"], instance) is not None, (
                f"{path}: {instance!r} failed pattern {schema['pattern']}"
            )

    if type(instance) is int:
        if "minimum" in schema:
            assert instance >= schema["minimum"], f"{path}: {instance} < {schema['minimum']}"
        if "maximum" in schema:
            assert instance <= schema["maximum"], f"{path}: {instance} > {schema['maximum']}"

    if isinstance(instance, list):
        if "maxItems" in schema:
            assert len(instance) <= schema["maxItems"], f"{path}: len > maxItems"
        if "items" in schema:
            for idx, item in enumerate(instance):
                _validate_schema(item, schema["items"], root, f"{path}[{idx}]")

    if isinstance(instance, dict):
        if "required" in schema:
            for req in schema["required"]:
                assert req in instance, f"{path}: missing required key {req!r}"
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(instance) - set(props)
            assert not extra, f"{path}: unexpected extra keys {extra}"
        for key, sub in props.items():
            if key in instance:
                _validate_schema(instance[key], sub, root, f"{path}.{key}")


def assert_valid_market_context(ctx: dict[str, Any]) -> None:
    # Exact key order and wire round-trip
    assert list(ctx["features"].keys()) == list(FEATURE_ORDER)
    assert ctx["schema_version"] == SCHEMA_VERSION
    assert ctx["algorithm_version"] == ALGORITHM_VERSION
    assert ctx["descriptive_only"] is True
    roundtripped = json.loads(canonical_json(ctx))
    if SCHEMA_PATH.exists():
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        _validate_schema(roundtripped, schema, schema)


# ---------------------------------------------------------------------------
# F04: Activity (HYP-R2-01) and Compression (QR1-F01 / flow_var_5m_pop48_z288_v1)
# ---------------------------------------------------------------------------
def test_f04_proxy_distinction_documented_without_altering_wire_keys():
    assert COMPRESSION_PROXY_ID == "flow_var_5m_pop48_z288_v1"
    assert "S7-ES-02" in COMPRESSION_STAGE7_DISTINCTION
    assert "flow_logvar_1h_samp144_pct30d_v1" in COMPRESSION_STAGE7_DISTINCTION
    assert "not a source-paper replication" in COMPRESSION_STAGE7_DISTINCTION


def test_f04_compression_endpoints_zero_volume_missing_and_out_of_range_taker():
    bars_map = make_base_bars()

    # 1. Exact buy-only (x=+1) and sell-only (x=-1) endpoints in alternating pattern -> OK
    alt_m5 = tuple(
        replace(
            b,
            volume=Decimal(100),
            taker_buy_volume=Decimal(100) if (i % 3 == 0) else Decimal(0),
        )
        for i, b in enumerate(bars_map["5m"])
    )
    # Give the final 48 bars lower variance so baseline is non-flat (s > 0)
    alt_m5_list = list(alt_m5)
    for i in range(len(alt_m5_list) - 100, len(alt_m5_list)):
        alt_m5_list[i] = replace(alt_m5_list[i], taker_buy_volume=Decimal(50))
    ctx_ok = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": tuple(alt_m5_list)},
        issues={},
        tick=TICK,
    )
    assert_valid_market_context(ctx_ok)
    assert ctx_ok["features"]["compression"]["status"] == "OK"
    assert Decimal(ctx_ok["features"]["compression"]["values"]["variance"]) == Decimal(0)
    assert Decimal(ctx_ok["features"]["compression"]["values"]["z"]) > Decimal(0)

    # 2. Single V=0 (including B=0) bar in the 336-bar window -> ZERO_VOLUME_WINDOW
    zero_one = list(bars_map["5m"])
    zero_one[-200] = replace(zero_one[-200], volume=Decimal(0), taker_buy_volume=Decimal(0))
    ctx_zv = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": tuple(zero_one)},
        issues={},
        tick=TICK,
    )
    assert_valid_market_context(ctx_zv)
    assert ctx_zv["features"]["compression"]["status"] == "ZERO_VOLUME_WINDOW"
    assert ctx_zv["features"]["compression"]["reason"] == "ZERO_VOLUME_WINDOW"
    assert ctx_zv["features"]["compression"]["values"] is None
    # Activity (trailing 12 bars) and price-only blocks survive!
    assert ctx_zv["features"]["activity"]["status"] == "OK"
    assert ctx_zv["features"]["regime"]["status"] == "OK"

    # 3. Missing taker -> DATA_UNAVAILABLE; negative/excess taker -> INVALID_INPUT
    for bad_taker, exp_status, exp_reason in (
        (None, "DATA_UNAVAILABLE", "TAKER_BUY_VOLUME_UNAVAILABLE"),
        (Decimal(-1), "INVALID_INPUT", "TAKER_VOLUME_INVALID"),
        (Decimal(101), "INVALID_INPUT", "TAKER_VOLUME_INVALID"),
    ):
        m5_bad = list(bars_map["5m"])
        m5_bad[-1] = replace(m5_bad[-1], taker_buy_volume=bad_taker)
        ctx_bad = build_market_context(
            symbol=SYMBOL,
            namespace="RESEARCH_OFFLINE",
            basis="ARCHIVE_FINAL_BAR",
            as_of_ms=NOW,
            end_ms=NOW,
            source_sha=SOURCE_SHA,
            generation=1,
            bars={**bars_map, "5m": tuple(m5_bad)},
            issues={},
            tick=TICK,
        )
        assert_valid_market_context(ctx_bad)
        for blk in ("compression", "activity", "flow"):
            assert ctx_bad["features"][blk]["status"] == exp_status
            assert ctx_bad["features"][blk]["reason"] == exp_reason
        # Price-only blocks MUST survive taker defects!
        assert ctx_bad["features"]["regime"]["status"] == "OK"
        assert ctx_bad["features"]["vp7"]["status"] == "OK"
        assert ctx_bad["features"]["vp14"]["status"] == "OK"
        assert ctx_bad["features"]["pools"]["status"] == "OK"


def test_f04_compression_flat_baseline_clamp_and_strictly_prior_baseline():
    bars_map = make_base_bars()

    # 1. Flat baseline (constant x across all 336 bars -> s=0 -> DATA_UNAVAILABLE/FLAT_BASELINE)
    flat_m5 = tuple(replace(b, volume=Decimal(100), taker_buy_volume=Decimal(50)) for b in bars_map["5m"])
    ctx_flat = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": flat_m5},
        issues={},
        tick=TICK,
    )
    assert_valid_market_context(ctx_flat)
    assert ctx_flat["features"]["compression"]["status"] == "DATA_UNAVAILABLE"
    assert ctx_flat["features"]["compression"]["reason"] == "FLAT_BASELINE"
    assert ctx_flat["features"]["compression"]["values"] is None

    # 2. Strictly prior baseline + clamp at +5 and -5:
    # Build 336 bars where baseline variances v_47..v_334 have tiny non-zero std s,
    # then make current bar v_335 jump dramatically lower (+5 clamp) or higher (-5 clamp).
    m5_pos = list(make_series("5m", 336, end_ms=NOW, volume=100, taker=50))
    # Baseline bars 0..334: small periodic variation with a tiny perturbation on bar 0 so s > 0
    for i in range(335):
        m5_pos[i] = replace(m5_pos[i], taker_buy_volume=Decimal(80 if i % 2 == 0 else 20))
    m5_pos[0] = replace(m5_pos[0], taker_buy_volume=Decimal(81))
    # Final bar 335 pushes v_current down or up massively
    m5_pos_hi = list(m5_pos)
    m5_pos_hi[-1] = replace(m5_pos_hi[-1], taker_buy_volume=Decimal(50))
    ctx_hi = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": tuple(m5_pos_hi)},
        issues={},
        tick=TICK,
    )
    assert ctx_hi["features"]["compression"]["status"] == "OK"
    assert Decimal(ctx_hi["features"]["compression"]["values"]["z"]) == Decimal(5)

    m5_neg = list(m5_pos)
    m5_neg[-1] = replace(m5_neg[-1], taker_buy_volume=Decimal(100))
    ctx_neg = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": tuple(m5_neg)},
        issues={},
        tick=TICK,
    )
    assert ctx_neg["features"]["compression"]["status"] == "OK"
    assert Decimal(ctx_neg["features"]["compression"]["values"]["z"]) == Decimal(-5)

    # 3. Verify strictly prior baseline: changing ONLY bar 335 does not shift m or s,
    # so with constant baseline variances except bar 0, if all 288 baseline v's were identical
    # (s=0) then even changing bar 335 to extreme still yields FLAT_BASELINE!
    m5_const_base = list(make_series("5m", 336, end_ms=NOW, volume=100, taker=50))
    m5_const_base[-1] = replace(m5_const_base[-1], taker_buy_volume=Decimal(100))
    ctx_prior = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": tuple(m5_const_base)},
        issues={},
        tick=TICK,
    )
    assert ctx_prior["features"]["compression"]["status"] == "DATA_UNAVAILABLE"
    assert ctx_prior["features"]["compression"]["reason"] == "FLAT_BASELINE"


def test_f04_outcome_independent_forward_grid_eligibility():
    # Score every eligible 5m grid origin forward across 3 symbols without outcome peeking
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        bars_map = make_base_bars(end_ms=NOW, symbol=sym)
        statuses = []
        for step_idx in range(4):
            e_ms = NOW - (3 - step_idx) * FRAMES_MS["5m"]
            ctx = build_market_context(
                symbol=sym,
                namespace="RESEARCH_OFFLINE",
                basis="ARCHIVE_FINAL_BAR",
                as_of_ms=e_ms,
                end_ms=e_ms,
                source_sha=SOURCE_SHA,
                generation=1,
                bars=bars_map,
                issues={},
                tick=TICK,
            )
            assert_valid_market_context(ctx)
            statuses.append(ctx["features"]["compression"]["status"])
        assert statuses == ["OK", "OK", "OK", "OK"]


# ---------------------------------------------------------------------------
# F05: OI dimensional & PIT contract + dual lag masks (+5m / +15m) + funding
# ---------------------------------------------------------------------------
def test_f05_oi_absent_and_taker_only_survival():
    bars_map = make_base_bars()
    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
    )
    assert_valid_market_context(ctx)
    oi_blk = ctx["features"]["oi"]
    assert oi_blk["status"] == "DATA_UNAVAILABLE"
    assert oi_blk["reason"] == "MISSING"
    assert oi_blk["available_ms"] is None
    assert oi_blk["values"]["lag5"]["status"] == "MISSING"
    assert oi_blk["values"]["lag15"]["status"] == "MISSING"
    assert oi_blk["values"]["lag5"]["delta_base"] is None
    assert oi_blk["values"]["lag15"]["delta_base"] is None
    # Taker-only activity survives independently!
    assert ctx["features"]["activity"]["status"] == "OK"


def test_f05_oi_quote_substituted_and_invalid_quantities():
    bars_map = make_base_bars()
    # Quote/notional substituted (quantity=None) -> INVALID_INPUT
    pts = make_verified_oi(NOW, 300_000)
    pts[6] = replace(pts[6], quantity=None, notional=Decimal(999999))
    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts,
    )
    assert_valid_market_context(ctx)
    assert ctx["features"]["oi"]["values"]["lag5"]["status"] == "INVALID_INPUT"
    assert ctx["features"]["oi"]["values"]["lag5"]["delta_base"] is None
    assert ctx["features"]["activity"]["status"] == "OK"

    # Negative quantity and NaN quantity -> INVALID_INPUT on OI mask only
    for bad_qty in (Decimal("-0.1"), Decimal("NaN")):
        pts_bad = make_verified_oi(NOW, 300_000)
        pts_bad[3] = replace(pts_bad[3], quantity=bad_qty)
        ctx_bad = build_market_context(
            symbol=SYMBOL,
            namespace="RESEARCH_OFFLINE",
            basis="ARCHIVE_FINAL_BAR",
            as_of_ms=NOW,
            end_ms=NOW,
            source_sha=SOURCE_SHA,
            generation=1,
            bars=bars_map,
            issues={},
            tick=TICK,
            oi=pts_bad,
        )
        assert_valid_market_context(ctx_bad)
        assert ctx_bad["features"]["oi"]["values"]["lag5"]["status"] == "INVALID_INPUT"
        assert ctx_bad["features"]["activity"]["status"] == "OK"


def test_f05_oi_unit_verification_base_contract_unknown_and_changed_multiplier():
    bars_map = make_base_bars()
    funding = (FundingPoint(SYMBOL, NOW - HOUR_MS, NOW - HOUR_MS, NOW - HOUR_MS, Decimal("0.0001")),)

    # 1. Unit-verified BASE on lag5 + scaled CONTRACT on lag15 -> BOTH OK
    pts_5 = make_verified_oi(NOW, 300_000, unit="BASE", step_delta=Decimal(10))
    pts_15 = make_verified_oi(
        NOW,
        900_000,
        unit="CONTRACT",
        base_per_contract=Decimal("0.01"),
        step_delta=Decimal(500),
        start_qty=Decimal(10000),
    )
    # Test lag5 BASE alone
    ctx_base = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_5,
        funding=funding,
    )
    assert_valid_market_context(ctx_base)
    assert ctx_base["features"]["oi"]["status"] == "OK"
    assert ctx_base["features"]["oi"]["values"]["lag5"]["status"] == "OK"
    assert ctx_base["features"]["oi"]["values"]["lag5"]["base_asset"] == "BTC"
    assert ctx_base["features"]["oi"]["values"]["lag5"]["delta_base"] == "120"
    assert ctx_base["features"]["oi"]["values"]["lag15"]["status"] == "MISSING"
    assert ctx_base["features"]["oi"]["values"]["lag15"]["delta_base"] is None
    # Single-mask OI failure still marks overall context PARTIAL with reason="oi"!
    assert ctx_base["context_status"] == "PARTIAL"
    assert ctx_base["context_reason"] == "oi"

    # Test lag15 CONTRACT alone (delta = 12 * 500 * 0.01 = 60.00)
    ctx_contract = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_15,
        funding=funding,
    )
    assert_valid_market_context(ctx_contract)
    assert ctx_contract["features"]["oi"]["status"] == "OK"
    assert ctx_contract["features"]["oi"]["values"]["lag15"]["status"] == "OK"
    assert Decimal(ctx_contract["features"]["oi"]["values"]["lag15"]["delta_base"]) == Decimal(60)
    assert ctx_contract["features"]["oi"]["values"]["lag5"]["status"] == "MISSING"
    assert ctx_contract["context_status"] == "PARTIAL"
    assert ctx_contract["context_reason"] == "oi"

    # 2. BASE without positive unit certificate -> UNIT_UNKNOWN
    no_cert = [replace(p, unit_evidence_sha=None) for p in pts_5]
    # 3. BASE with future unit_available_ms > T -> UNIT_UNKNOWN
    future_cert = [replace(p, unit_available_ms=NOW + 1) for p in pts_5]
    # 4. Wrong underlying asset -> UNIT_UNKNOWN
    wrong_asset = [replace(p, base_asset="ETH") for p in pts_5]
    # 5. Changed multiplier mid-hour -> UNIT_UNKNOWN
    changed_mult = list(pts_15)
    changed_mult[7] = replace(changed_mult[7], base_per_contract=Decimal("0.02"))
    # 6. Unknown unit -> UNIT_UNKNOWN
    unknown_unit = [replace(p, unit="UNKNOWN") for p in pts_5]

    for bad_oi, mask_key in (
        (no_cert, "lag5"),
        (future_cert, "lag5"),
        (wrong_asset, "lag5"),
        (changed_mult, "lag15"),
        (unknown_unit, "lag5"),
    ):
        ctx_u = build_market_context(
            symbol=SYMBOL,
            namespace="RESEARCH_OFFLINE",
            basis="ARCHIVE_FINAL_BAR",
            as_of_ms=NOW,
            end_ms=NOW,
            source_sha=SOURCE_SHA,
            generation=1,
            bars=bars_map,
            issues={},
            tick=TICK,
            oi=bad_oi,
        )
        assert_valid_market_context(ctx_u)
        assert ctx_u["features"]["oi"]["values"][mask_key]["status"] == "UNIT_UNKNOWN"
        assert ctx_u["features"]["oi"]["values"][mask_key]["delta_base"] is None


def test_f05_oi_volume_exact_equality_and_one_quantum_breach():
    bars_map = make_base_bars()
    # Every 5m bar has volume = 100.
    # Exact equality abs(dq) == 100 passes!
    eq_pts = make_verified_oi(NOW, 300_000, step_delta=Decimal(100))
    ctx_eq = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=eq_pts,
    )
    assert_valid_market_context(ctx_eq)
    assert ctx_eq["features"]["oi"]["values"]["lag5"]["status"] == "OK"
    assert ctx_eq["features"]["oi"]["values"]["lag5"]["delta_base"] == "1200"

    # One-quantum breach on one 5m subinterval -> VOLUME_VIOLATION!
    breach_pts = list(eq_pts)
    breach_pts[5] = replace(breach_pts[5], quantity=breach_pts[4].quantity + Decimal("100.00000001"))
    for k in range(6, 13):
        breach_pts[k] = replace(breach_pts[k], quantity=breach_pts[k - 1].quantity)
    ctx_br = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=breach_pts,
    )
    assert_valid_market_context(ctx_br)
    assert ctx_br["features"]["oi"]["values"]["lag5"]["status"] == "VOLUME_VIOLATION"
    assert ctx_br["features"]["oi"]["values"]["lag5"]["delta_base"] is None


def test_f05_oi_gap_not_visible_stale_live_receipt_and_epoch_zero():
    bars_map = make_base_bars()

    # 1. Interior gap (drop point 6 of 13) -> GAP
    pts_gap = make_verified_oi(NOW, 300_000)
    del pts_gap[6]
    ctx_gap = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_gap,
    )
    assert ctx_gap["features"]["oi"]["values"]["lag5"]["status"] == "GAP"

    # 2. Duplicate event_ms -> GAP
    pts_dup = make_verified_oi(NOW, 300_000)
    pts_dup.insert(4, pts_dup[4])
    ctx_dup = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_dup,
    )
    assert ctx_dup["features"]["oi"]["values"]["lag5"]["status"] == "GAP"

    # 3. NOT_VISIBLE: observed point (available_ms <= T) with receipt_ms == T + 1 hides availability
    pts_nv = make_verified_oi(NOW, 300_000, receipt_offset_ms=1)
    ctx_nv = build_market_context(
        symbol=SYMBOL,
        namespace="LIVE_PUBLIC",
        basis="DURABLE_PUBLICATION",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_nv,
    )
    assert_valid_market_context(ctx_nv)
    m5 = ctx_nv["features"]["oi"]["values"]["lag5"]
    assert m5["status"] == "NOT_VISIBLE"
    assert m5["available_ms"] is None
    assert m5["receipt_ms"] is None
    assert m5["delta_base"] is None

    # 4. Exact STALE boundaries for +5m (limit = 600_000) and +15m (limit = 1_200_000)
    pts_both_by_ts = {
        pt.event_ms: pt
        for pt in (*make_verified_oi(NOW, 900_000), *make_verified_oi(NOW, 300_000))
    }
    pts_both = [pts_both_by_ts[k] for k in sorted(pts_both_by_ts)]

    # At T = NOW + 300_000: lag5 age = 600_000 (OK!), lag15 age = 1_200_000 (OK!)
    ctx_edge_ok = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW + 300_000,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_both,
    )
    assert ctx_edge_ok["features"]["oi"]["values"]["lag5"]["status"] == "OK"
    assert ctx_edge_ok["features"]["oi"]["values"]["lag15"]["status"] == "OK"

    # At T = NOW + 300_001: lag5 age = 600_001 (STALE!), lag15 age = 1_200_001 (STALE!)
    ctx_edge_stale = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW + 300_001,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_both,
    )
    assert ctx_edge_stale["features"]["oi"]["values"]["lag5"]["status"] == "STALE"
    assert ctx_edge_stale["features"]["oi"]["values"]["lag15"]["status"] == "STALE"
    assert ctx_edge_stale["features"]["oi"]["status"] == "DATA_UNAVAILABLE"
    assert ctx_edge_stale["features"]["oi"]["reason"] == "STALE"

    # 5. Live lane requires receipt_ms on OI points
    pts_no_rec = make_verified_oi(NOW, 300_000, include_receipt=False)
    ctx_live_norec = build_market_context(
        symbol=SYMBOL,
        namespace="LIVE_PUBLIC",
        basis="DURABLE_PUBLICATION",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        oi=pts_no_rec,
    )
    assert ctx_live_norec["features"]["oi"]["values"]["lag5"]["status"] == "INVALID_INPUT"

    # 6. Epoch-zero clipping when H < 1h + 15m
    ctx_epoch = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="SYNTHETIC",
        as_of_ms=HOUR_MS,
        end_ms=HOUR_MS,
        source_sha=SOURCE_SHA,
        generation=0,
        bars={},
        issues={},
        tick=TICK,
    )
    assert_valid_market_context(ctx_epoch)
    assert ctx_epoch["context_status"] == "UNAVAILABLE"
    assert ctx_epoch["context_reason"] == "regime"
    assert ctx_epoch["features"]["oi"]["values"]["lag5"]["start_ms"] == 0
    assert ctx_epoch["features"]["oi"]["values"]["lag5"]["status"] == "MISSING"
    assert ctx_epoch["features"]["oi"]["values"]["lag15"]["start_ms"] == 0
    assert ctx_epoch["features"]["oi"]["values"]["lag15"]["status"] == "MISSING"


def test_f05_funding_freshness_staleness_and_ambiguity():
    bars_map = make_base_bars()

    # Exact freshness boundary (age == 90_000_000) -> OK
    f_ok = (
        FundingPoint(
            SYMBOL,
            NOW - FUNDING_MAX_AGE_MS,
            NOW - FUNDING_MAX_AGE_MS,
            NOW - FUNDING_MAX_AGE_MS,
            Decimal("-0.00015"),
        ),
    )
    ctx_ok = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        funding=f_ok,
    )
    assert_valid_market_context(ctx_ok)
    assert ctx_ok["features"]["funding"]["status"] == "OK"
    assert ctx_ok["features"]["funding"]["event_ms"] == NOW - FUNDING_MAX_AGE_MS
    assert ctx_ok["features"]["funding"]["values"] == {
        "rate": "-0.00015",
        "age_ms": FUNDING_MAX_AGE_MS,
    }

    # 1ms past freshness boundary -> STALE / FUNDING_STALE, event_ms = E
    f_stale = (
        FundingPoint(
            SYMBOL,
            NOW - FUNDING_MAX_AGE_MS - 1,
            NOW - FUNDING_MAX_AGE_MS - 1,
            None,
            Decimal("0.0001"),
        ),
    )
    ctx_stale = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        funding=f_stale,
    )
    assert_valid_market_context(ctx_stale)
    assert ctx_stale["features"]["funding"]["status"] == "STALE"
    assert ctx_stale["features"]["funding"]["reason"] == "FUNDING_STALE"
    assert ctx_stale["features"]["funding"]["event_ms"] == NOW
    assert ctx_stale["features"]["funding"]["values"] is None

    # Duplicate / conflicting settled rates at one event -> INVALID_INPUT / AMBIGUOUS_FUNDING
    f_dup = (
        FundingPoint(SYMBOL, NOW - HOUR_MS, NOW - HOUR_MS, None, Decimal("0.0001")),
        FundingPoint(SYMBOL, NOW - HOUR_MS, NOW - HOUR_MS, None, Decimal("0.0002")),
    )
    ctx_dup = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        funding=f_dup,
    )
    assert_valid_market_context(ctx_dup)
    assert ctx_dup["features"]["funding"]["status"] == "INVALID_INPUT"
    assert ctx_dup["features"]["funding"]["reason"] == "AMBIGUOUS_FUNDING"

    # Live lane requires receipt_ms on funding
    f_live_norec = (FundingPoint(SYMBOL, NOW - HOUR_MS, NOW - HOUR_MS, None, Decimal("0.0001")),)
    ctx_lnr = build_market_context(
        symbol=SYMBOL,
        namespace="LIVE_PUBLIC",
        basis="DURABLE_PUBLICATION",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        funding=f_live_norec,
    )
    assert ctx_lnr["features"]["funding"]["status"] == "INVALID_INPUT"
    assert ctx_lnr["features"]["funding"]["reason"] == "RECEIPT_REQUIRED"


def test_whole_call_validation_rejects_malformed_inputs_and_returns_newly_owned():
    bars_map = make_base_bars()
    common = {
        "symbol": SYMBOL,
        "namespace": "RESEARCH_OFFLINE",
        "basis": "ARCHIVE_FINAL_BAR",
        "as_of_ms": NOW,
        "end_ms": NOW,
        "source_sha": SOURCE_SHA,
        "generation": 1,
        "bars": bars_map,
        "issues": {},
        "tick": TICK,
    }

    bad_overrides = [
        {"symbol": "DOGEUSDT"},
        {"namespace": "OTHER"},
        {"namespace": "LIVE_PUBLIC", "basis": "ARCHIVE_FINAL_BAR"},
        {"namespace": "RESEARCH_OFFLINE", "basis": "DURABLE_PUBLICATION"},
        {"end_ms": NOW + FRAMES_MS["5m"]},  # end_ms > as_of_ms
        {"end_ms": NOW - 1},  # off 5m grid
        {"as_of_ms": True},  # bool as int
        {"source_sha": "not-a-sha"},
        {"generation": -1},
        {"tick": 0.01},  # binary float
        {"tick": Decimal(0)},
        {"tick": Decimal("NaN")},
        {"bars": {**bars_map, "2h": ()}},
        {"issues": {"2h": "DATA_GAP:2h"}},
    ]
    for override in bad_overrides:
        with pytest.raises(ValueError, match="^INVALID_INPUT$"):
            build_market_context(**{**common, **override})

    # Mixed symbol, duplicate open_ms, invalid OHLC envelope, binary float in bar, NaN in bar
    bad_m5_cases = [
        (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], symbol="ETHUSDT")),
        (*bars_map["5m"][:-1], bars_map["5m"][-2]),  # duplicate open_ms
        (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], low=Decimal(105))),  # low > close
        (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], close=100.0)),  # type: ignore[arg-type]
        (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], volume=Decimal("NaN"))),
        (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], available_ms=NOW - 1)),  # avail < close
    ]
    for bad_m5 in bad_m5_cases:
        with pytest.raises(ValueError, match="^INVALID_INPUT$"):
            build_market_context(**{**common, "bars": {**bars_map, "5m": bad_m5}})

    # Float in compute_rolling_vp rejected
    with pytest.raises(ValueError, match="^INVALID_INPUT$"):
        compute_rolling_vp(bars_map["5m"][-12:], 5.0, TICK)  # type: ignore[arg-type]

    # Newly owned return values: mutating output cannot corrupt next call
    acc = RollingVpAccumulator()
    out1 = build_market_context(**common, accumulator=acc)
    snap1 = canonical_json(out1)
    out1["features"]["vp7"]["values"]["poc"] = "999999"  # type: ignore[index]
    out2 = build_market_context(**common, accumulator=acc)
    assert canonical_json(out2) == snap1
