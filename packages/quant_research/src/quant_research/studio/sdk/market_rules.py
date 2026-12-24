"""Explicit MarketRuleSchedule (APPROXIMATE_SCENARIO / VENUE_RULES_V1_SNAPSHOT), SymbolMarginSchedule (UNVERIFIED), and VenueStatusRegistry."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

from ...step4.dev_loader import DEV_CUTOFF_MS, WARMUP_START_MS
from ...step4.lanes.common import (
    MarginTierSpec,
    MarketFilterRule,
    MarketRuleSchedule,
    SymbolMarginSchedule,
)
from ...step4.universe import DEV_24_SYMBOLS, VenueStatusRegistry
from ..data import sha256_json

VENUE_RULES_V1_SCHEMA_VERSION: str = "VENUE_RULES_V1"
VENUE_RULES_V1_PRECISION_STATUS: str = "VENUE_RULES_V1_SNAPSHOT"
_VENUE_DECIMAL_CTX = Context(prec=40, rounding=ROUND_HALF_EVEN)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# Explicit approximate scenario filter parameters reflecting modern Binance USD-M Perp limits.
# Exact historical exchangeInfo filter change notices are NOT present in the offline archive,
# so every rule is transparently stamped precision_status="APPROXIMATE_SCENARIO".
# Any capital claim at $500/$1,000 requires live/archived exchangeInfo verification for finalist symbols.
APPROX_FILTER_SPECS: dict[str, tuple[str, str, str, str, str]] = {
    # symbol: (step_size, tick_size, min_qty, max_qty, min_notional)
    "BTCUSDT": ("0.001", "0.10", "0.001", "1000", "100"),
    "ETHUSDT": ("0.001", "0.01", "0.001", "10000", "20"),
    "SOLUSDT": ("0.01", "0.01", "0.01", "100000", "5"),
    "BNBUSDT": ("0.01", "0.01", "0.01", "100000", "5"),
    "LINKUSDT": ("0.01", "0.001", "0.01", "100000", "5"),
    "AAVEUSDT": ("0.1", "0.01", "0.1", "100000", "5"),
    "ADAUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "APTUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "ARBUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "ATOMUSDT": ("0.01", "0.001", "0.01", "1000000", "5"),
    "AVAXUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "BCHUSDT": ("0.001", "0.01", "0.001", "100000", "5"),
    "DOGEUSDT": ("1", "0.00001", "1", "100000000", "5"),
    "DOTUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "ETCUSDT": ("0.01", "0.001", "0.01", "1000000", "5"),
    "FILUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "FTMUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "LTCUSDT": ("0.001", "0.01", "0.001", "100000", "5"),
    "MATICUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "NEARUSDT": ("1", "0.001", "1", "10000000", "5"),
    "OPUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "SUIUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "UNIUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "XRPUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
}


def build_approximate_market_rules(
    symbols: Sequence[str] = DEV_24_SYMBOLS,
) -> MarketRuleSchedule:
    """Build explicit APPROXIMATE_SCENARIO MarketRuleSchedule (no silent generic fallback)."""
    rules: list[MarketFilterRule] = []
    for sym in sorted(set(symbols)):
        step_s, tick_s, minq_s, maxq_s, minn_s = APPROX_FILTER_SPECS[sym]
        spec_payload = {
            "symbol": sym,
            "step_size": step_s,
            "tick_size": tick_s,
            "min_qty": minq_s,
            "max_qty": maxq_s,
            "min_notional": minn_s,
            "status": "APPROXIMATE_SCENARIO",
            "effective_start_ms": WARMUP_START_MS,
            "effective_end_ms": DEV_CUTOFF_MS,
        }
        rules.append(
            MarketFilterRule(
                symbol=sym,
                step_size=Decimal(step_s),
                tick_size=Decimal(tick_s),
                min_qty=Decimal(minq_s),
                max_qty=Decimal(maxq_s),
                min_notional=Decimal(minn_s),
                effective_start_ms=WARMUP_START_MS,
                effective_end_ms=DEV_CUTOFF_MS,
                published_ms=WARMUP_START_MS,
                rule_source="binance_usdm_approximate_modern_scenario_v1_unverified_historical_notices",
                rule_hash=sha256_json(spec_payload),
                precision_status="APPROXIMATE_SCENARIO",
                contract_multiplier=Decimal("1"),
                price_ref_convention="asof_known_close",
                dust_policy="close_residual_to_zero",
                reduce_only_bypasses_min_notional=True,
            )
        )
    return MarketRuleSchedule(rules)


def build_scenario_margin_schedules(
    symbols: Sequence[str] = DEV_24_SYMBOLS,
) -> dict[str, SymbolMarginSchedule]:
    """Build honest UNVERIFIED conservative scenario margin schedules (IM=20%, MM=5% up to $50k).

    Per PACK-2 Final QA (RULES: BLOCKED), exact historical per-symbol Binance USD-M leverage-bracket
    tables are NOT present in the offline archive, so dominance over historical venue tiers cannot
    be certified. Stamping provenance_status="UNVERIFIED" ensures the unmodified R2 engine runs the
    full 5m simultaneous adverse-mark check while transparently emitting SAFETY_UNVERIFIED
    (diagnostic only; replay_valid=True, certification_valid=False, personal capital BLOCKED).
    """
    tiers = (
        MarginTierSpec(
            max_notional_usdt=50_000.0,
            init_margin_rate=0.20,
            maint_margin_rate=0.05,
            maint_amount_usdt=0.0,
        ),
        MarginTierSpec(
            max_notional_usdt=250_000.0,
            init_margin_rate=0.25,
            maint_margin_rate=0.10,
            maint_amount_usdt=0.0,
        ),
        MarginTierSpec(
            max_notional_usdt=10_000_000.0,
            init_margin_rate=0.50,
            maint_margin_rate=0.20,
            maint_amount_usdt=0.0,
        ),
    )
    out: dict[str, SymbolMarginSchedule] = {}
    for sym in sorted(set(symbols)):
        src_payload = {
            "symbol": sym,
            "source_id": "step42_r1_unverified_scenario_margin_im20_mm05_v1",
            "provenance_status": "UNVERIFIED",
            "tiers": [
                (t.max_notional_usdt, t.init_margin_rate, t.maint_margin_rate) for t in tiers
            ],
            "effective_start_ms": WARMUP_START_MS,
            "effective_end_ms": DEV_CUTOFF_MS,
        }
        out[sym] = SymbolMarginSchedule(
            symbol=sym,
            tiers=tiers,
            provenance_status="UNVERIFIED",
            source_id="step42_r1_unverified_scenario_margin_im20_mm05_v1",
            source_hash=sha256_json(src_payload),
            effective_start_ms=WARMUP_START_MS,
            effective_end_ms=DEV_CUTOFF_MS,
        )
    return out


def build_default_venue_registry() -> VenueStatusRegistry:
    """Return canonical VenueStatusRegistry (hard FTM/MATIC ceilings enforced automatically)."""
    return VenueStatusRegistry(events=(), settlements=(), default_status="ACTIVE")


def _reject_json_float(token: str) -> Any:
    raise ValueError(f"Binary JSON float literal forbidden in VENUE_RULES_V1: {token!r}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key forbidden in VENUE_RULES_V1: {key!r}")
        obj[key] = val
    return obj


def _require_non_empty_str(value: Any, *, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _validate_utc_ms(value: Any, *, name: str) -> int:
    if type(value) is not int or value < 0 or value >= 2**63:
        raise ValueError(f"Invalid UTC ms for {name}: {value!r}")
    return value


def _parse_exact_decimal(value: Any, *, name: str) -> Decimal:
    if type(value) in (bool, float):
        raise ValueError(f"{name} rejects {type(value).__name__}: {value!r}")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty string")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal string for {name}: {value!r}") from exc
    else:
        raise ValueError(f"{name} must be Decimal/int/str, got {type(value).__name__}")  # noqa: TRY004
    if not result.is_finite():
        raise ValueError(f"Non-finite Decimal for {name}: {value!r}")
    return result


def _canonical_jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k in sorted(value.keys(), key=str):
            if type(k) is not str:
                raise ValueError(f"VENUE_RULES_V1 JSON key must be str, got {type(k).__name__}")
            out[k] = _canonical_jsonable(value[k])
        return out
    if isinstance(value, (list, tuple)):
        return [_canonical_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise ValueError(f"Unsupported VENUE_RULES_V1 canonical JSON value type: {type(value).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        _canonical_jsonable(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_venue_filter_rule(
    sym: str,
    raw: Any,
    *,
    snapshot_ms: int,
    source_origin: str,
    term_basis: str,
    snapshot_sha256: str,
) -> MarketFilterRule:
    if not isinstance(raw, Mapping):
        raise ValueError(f"VENUE_RULES_V1 filter entry for {sym} must be a mapping")  # noqa: TRY004
    entry_sym = _require_non_empty_str(raw.get("symbol"), name=f"filters.{sym}.symbol")
    if entry_sym != sym:
        raise ValueError(f"VENUE_RULES_V1 filter key mismatch: key={sym!r}, symbol={entry_sym!r}")

    eff_from = _validate_utc_ms(raw.get("effective_from_ms"), name=f"filters.{sym}.effective_from_ms")
    eff_to = raw.get("effective_to_ms")
    if eff_to is not None:
        eff_to = _validate_utc_ms(eff_to, name=f"filters.{sym}.effective_to_ms")
        if eff_to <= eff_from:
            raise ValueError(
                f"VENUE_RULES_V1 filter {sym} effective_to_ms ({eff_to}) <= effective_from_ms ({eff_from})"
            )

    tick_size = _parse_exact_decimal(raw.get("tick_size"), name=f"filters.{sym}.tick_size")
    lot_step = _parse_exact_decimal(raw.get("lot_step"), name=f"filters.{sym}.lot_step")
    min_qty = _parse_exact_decimal(raw.get("min_qty"), name=f"filters.{sym}.min_qty")
    max_qty = _parse_exact_decimal(raw.get("max_qty"), name=f"filters.{sym}.max_qty")
    min_notional = _parse_exact_decimal(raw.get("min_notional"), name=f"filters.{sym}.min_notional")
    if tick_size <= 0 or lot_step <= 0 or max_qty <= 0 or min_qty < 0 or min_notional < 0:
        raise ValueError(f"VENUE_RULES_V1 filter {sym} has invalid bounds")
    if max_qty < min_qty:
        raise ValueError(f"VENUE_RULES_V1 filter {sym} max_qty ({max_qty}) < min_qty ({min_qty})")

    filter_version = _require_non_empty_str(
        raw.get("filter_version"), name=f"filters.{sym}.filter_version"
    )
    _require_non_empty_str(raw.get("source_note"), name=f"filters.{sym}.source_note")
    entry_basis = _require_non_empty_str(raw.get("term_basis"), name=f"filters.{sym}.term_basis")

    rule_payload = {
        "schema_version": VENUE_RULES_V1_SCHEMA_VERSION,
        "precision_status": VENUE_RULES_V1_PRECISION_STATUS,
        "snapshot_sha256": snapshot_sha256,
        "snapshot_ms": snapshot_ms,
        "source_origin": source_origin,
        "snapshot_term_basis": term_basis,
        "symbol": sym,
        "filter_version": filter_version,
        "term_basis": entry_basis,
        "effective_from_ms": eff_from,
        "effective_to_ms": eff_to,
        "step_size": str(lot_step),
        "tick_size": str(tick_size),
        "min_qty": str(min_qty),
        "max_qty": str(max_qty),
        "min_notional": str(min_notional),
    }
    # Point-in-time snapshot applied across DEV replay window is stamped transparently
    # as VENUE_RULES_V1_SNAPSHOT (never claims historical 2022-2026 certification).
    return MarketFilterRule(
        symbol=sym,
        step_size=lot_step,
        tick_size=tick_size,
        min_qty=min_qty,
        max_qty=max_qty,
        min_notional=min_notional,
        effective_start_ms=WARMUP_START_MS,
        effective_end_ms=DEV_CUTOFF_MS,
        published_ms=WARMUP_START_MS,
        rule_source=f"venue_rules_v1_snapshot:{source_origin}:{filter_version}:{snapshot_sha256[:12]}",
        rule_hash=sha256_json(rule_payload),
        precision_status=VENUE_RULES_V1_PRECISION_STATUS,  # type: ignore[arg-type]
        contract_multiplier=Decimal("1"),
        price_ref_convention="asof_known_close",
        dust_policy="close_residual_to_zero",
        reduce_only_bypasses_min_notional=True,
    )


def _parse_venue_margin_schedule(
    sym: str,
    raw: Any,
    *,
    source_origin: str,
    snapshot_sha256: str,
) -> SymbolMarginSchedule:
    if not isinstance(raw, Mapping):
        raise ValueError(f"VENUE_RULES_V1 margin_brackets.{sym} must be a mapping")  # noqa: TRY004
    entry_sym = _require_non_empty_str(raw.get("symbol"), name=f"margin_brackets.{sym}.symbol")
    if entry_sym != sym:
        raise ValueError(
            f"VENUE_RULES_V1 margin_brackets key mismatch: key={sym!r}, symbol={entry_sym!r}"
        )
    bracket_ms = _validate_utc_ms(
        raw.get("snapshot_ms"), name=f"margin_brackets.{sym}.snapshot_ms"
    )
    entry_basis = _require_non_empty_str(
        raw.get("term_basis"), name=f"margin_brackets.{sym}.term_basis"
    )
    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        raise ValueError(f"VENUE_RULES_V1 margin_brackets.{sym}.tiers must be a non-empty list")

    parsed_tiers: list[tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]] = []
    seen_brackets: set[int] = set()
    seen_floors: set[Decimal] = set()
    with localcontext(_VENUE_DECIMAL_CTX):
        for idx, tier in enumerate(raw_tiers):
            if not isinstance(tier, Mapping):
                raise ValueError(  # noqa: TRY004
                    f"VENUE_RULES_V1 margin_brackets.{sym}.tiers[{idx}] must be a mapping"
                )
            b_id = tier.get("bracket")
            if type(b_id) is not int or b_id < 1:
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym}.tiers[{idx}].bracket must be positive int"
                )
            init_lev = _parse_exact_decimal(
                tier.get("initial_leverage"), name=f"margin_brackets.{sym}.tiers[{idx}].initial_leverage"
            )
            floor = _parse_exact_decimal(
                tier.get("notional_floor"), name=f"margin_brackets.{sym}.tiers[{idx}].notional_floor"
            )
            cap = _parse_exact_decimal(
                tier.get("notional_cap"), name=f"margin_brackets.{sym}.tiers[{idx}].notional_cap"
            )
            mmr = _parse_exact_decimal(
                tier.get("maint_margin_ratio"),
                name=f"margin_brackets.{sym}.tiers[{idx}].maint_margin_ratio",
            )
            cum = _parse_exact_decimal(
                tier.get("cum_maint_amount"),
                name=f"margin_brackets.{sym}.tiers[{idx}].cum_maint_amount",
            )
            if floor < 0 or cap <= floor or init_lev < 1 or cum < 0:
                raise ValueError(f"VENUE_RULES_V1 margin_brackets.{sym} tier {b_id} out of bounds")
            imr = Decimal("1") / init_lev
            if not (Decimal("0") < mmr < imr <= Decimal("1")):
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} tier {b_id} violates 0 < mmr < 1/lev <= 1"
                )
            if b_id in seen_brackets:
                raise ValueError(f"VENUE_RULES_V1 margin_brackets.{sym} duplicate bracket {b_id}")
            if floor in seen_floors:
                raise ValueError(f"VENUE_RULES_V1 margin_brackets.{sym} duplicate floor {floor}")
            seen_brackets.add(b_id)
            seen_floors.add(floor)
            parsed_tiers.append((b_id, init_lev, imr, floor, cap, mmr, cum))

        by_bracket = sorted(parsed_tiers, key=lambda t: t[0])
        by_floor = sorted(parsed_tiers, key=lambda t: t[3])
        if by_bracket != by_floor:
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} bracket ordering disagrees with notional_floor"
            )
        if by_bracket[0][3] != Decimal("0"):
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} opening tier must start at notional_floor=0"
            )
        if by_bracket[0][6] != Decimal("0"):
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} opening tier must have cum_maint_amount=0, "
                f"got {by_bracket[0][6]}"
            )
        for i in range(len(by_bracket) - 1):
            curr = by_bracket[i]
            nxt = by_bracket[i + 1]
            if curr[4] != nxt[3]:
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} non-contiguous tiers between "
                    f"bracket {curr[0]} and {nxt[0]}"
                )
            if nxt[1] > curr[1]:
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} initial_leverage increased from "
                    f"bracket {curr[0]} ({curr[1]}) to {nxt[0]} ({nxt[1]})"
                )
            if nxt[5] < curr[5]:
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} maint_margin_ratio decreased from "
                    f"bracket {curr[0]} ({curr[5]}) to {nxt[0]} ({nxt[5]})"
                )
            if nxt[6] < curr[6]:
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} cum_maint_amount decreased from "
                    f"bracket {curr[0]} ({curr[6]}) to {nxt[0]} ({nxt[6]})"
                )
            boundary = curr[4]
            mm_left = boundary * curr[5] - curr[6]
            mm_right = boundary * nxt[5] - nxt[6]
            if mm_left <= Decimal("0"):
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} non-positive maintenance margin "
                    f"{mm_left} at boundary {boundary}"
                )
            if abs(mm_left - mm_right) > Decimal("1e-8"):
                raise ValueError(
                    f"VENUE_RULES_V1 margin_brackets.{sym} maintenance margin discontinuity at "
                    f"{boundary}: left={mm_left}, right={mm_right}"
                )

    tier_spec_list: list[MarginTierSpec] = []
    prev_f_cap: float | None = None
    prev_f_imr: float | None = None
    prev_f_mmr: float | None = None
    prev_f_cum: float | None = None
    for b_id, _init_lev, imr, _floor, cap, mmr, cum in by_bracket:
        f_cap = float(cap)
        f_imr = float(imr)
        f_mmr = float(mmr)
        f_cum = float(cum)
        if not all(math.isfinite(x) for x in (f_cap, f_imr, f_mmr, f_cum)):
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} tier {b_id} overflows finite float"
            )
        if f_cap <= 0.0 or f_cum < 0.0 or not (0.0 < f_mmr < f_imr <= 1.0):
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} tier {b_id} invalid after float conversion"
            )
        if prev_f_cap is not None and (
            f_cap <= prev_f_cap
            or f_mmr < prev_f_mmr  # type: ignore[operator]
            or f_imr < prev_f_imr  # type: ignore[operator]
            or f_cum < prev_f_cum  # type: ignore[operator]
        ):
            raise ValueError(
                f"VENUE_RULES_V1 margin_brackets.{sym} tier {b_id} loses strict ordering after float conversion"
            )
        prev_f_cap, prev_f_imr, prev_f_mmr, prev_f_cum = f_cap, f_imr, f_mmr, f_cum
        tier_spec_list.append(
            MarginTierSpec(
                max_notional_usdt=f_cap,
                init_margin_rate=f_imr,
                maint_margin_rate=f_mmr,
                maint_amount_usdt=f_cum,
            )
        )
    tier_specs = tuple(tier_spec_list)
    src_id = f"venue_rules_v1_snapshot:{source_origin}:{snapshot_sha256[:12]}"
    src_payload = {
        "schema_version": VENUE_RULES_V1_SCHEMA_VERSION,
        "precision_status": VENUE_RULES_V1_PRECISION_STATUS,
        "provenance_status": "UNVERIFIED",
        "snapshot_sha256": snapshot_sha256,
        "bracket_snapshot_ms": bracket_ms,
        "term_basis": entry_basis,
        "symbol": sym,
        "tiers": [
            (str(b_id), str(floor), str(cap), str(imr), str(mmr), str(cum))
            for b_id, _init_lev, imr, floor, cap, mmr, cum in by_bracket
        ],
    }
    # Point-in-time snapshot cannot certify historical 2022-2026 margin dominance:
    # keep provenance_status="UNVERIFIED" so replay emits SAFETY_UNVERIFIED / certification_valid=False.
    return SymbolMarginSchedule(
        symbol=sym,
        tiers=tier_specs,
        provenance_status="UNVERIFIED",
        source_id=src_id,
        source_hash=sha256_json(src_payload),
        effective_start_ms=WARMUP_START_MS,
        effective_end_ms=DEV_CUTOFF_MS,
    )


def load_venue_rules_v1_schedule(
    snapshot_path: str | Path,
    symbols: Sequence[str],
) -> tuple[MarketRuleSchedule, dict[str, SymbolMarginSchedule]]:
    """Fail-closed pure-stdlib loader for sealed ``VENUE_RULES_V1`` JSON snapshots.

    Validates binary-float absence, schema version, canonical ``snapshot_sha256``,
    requested symbol coverage, filter bounds, and contiguous margin brackets.
    Stamps rules transparently as ``precision_status="VENUE_RULES_V1_SNAPSHOT"``
    and margin schedules as ``provenance_status="UNVERIFIED"`` (point-in-time snapshot
    cannot claim historical 2022-2026 certification).
    """
    req_symbols = sorted(set(symbols))
    if not req_symbols:
        raise ValueError("load_venue_rules_v1_schedule requires at least one symbol")

    target = Path(snapshot_path)
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read VENUE_RULES_V1 snapshot {target}: {exc}") from exc

    try:
        data = json.loads(
            raw_text,
            parse_float=_reject_json_float,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except ValueError:
        raise
    except TypeError as exc:
        raise ValueError(f"Invalid JSON in VENUE_RULES_V1 snapshot {target}: {exc}") from exc

    if not isinstance(data, Mapping):
        raise ValueError("VENUE_RULES_V1 snapshot JSON must be an object")  # noqa: TRY004

    schema_version = data.get("schema_version")
    if schema_version != VENUE_RULES_V1_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported venue rules schema_version: {schema_version!r} "
            f"(expected {VENUE_RULES_V1_SCHEMA_VERSION!r})"
        )

    recorded_sha = data.get("snapshot_sha256")
    if type(recorded_sha) is not str or not _HEX64_RE.fullmatch(recorded_sha):
        raise ValueError("VENUE_RULES_V1 snapshot missing valid 64-hex 'snapshot_sha256'")

    unsigned_payload = {k: v for k, v in data.items() if k != "snapshot_sha256"}
    computed_sha = _sha256_canonical(unsigned_payload)
    if recorded_sha != computed_sha:
        raise ValueError(
            f"VENUE_RULES_V1 snapshot_sha256 mismatch: recorded={recorded_sha}, computed={computed_sha}"
        )

    snapshot_ms = _validate_utc_ms(data.get("snapshot_ms"), name="snapshot_ms")
    source_origin = _require_non_empty_str(data.get("source_origin"), name="source_origin")
    term_basis = _require_non_empty_str(data.get("term_basis"), name="term_basis")

    raw_filters = data.get("filters")
    if not isinstance(raw_filters, Mapping) or not raw_filters:
        raise ValueError("VENUE_RULES_V1 snapshot missing non-empty 'filters' mapping")
    missing_filters = [s for s in req_symbols if s not in raw_filters]
    if missing_filters:
        raise ValueError(f"VENUE_RULES_V1 snapshot filters missing symbols: {missing_filters}")

    raw_brackets = data.get("margin_brackets")
    if not isinstance(raw_brackets, Mapping) or not raw_brackets:
        raise ValueError("VENUE_RULES_V1 snapshot missing non-empty 'margin_brackets' mapping")
    missing_brackets = [s for s in req_symbols if s not in raw_brackets]
    if missing_brackets:
        raise ValueError(
            f"VENUE_RULES_V1 snapshot margin_brackets missing symbols: {missing_brackets}"
        )

    rules = [
        _parse_venue_filter_rule(
            sym,
            raw_filters[sym],
            snapshot_ms=snapshot_ms,
            source_origin=source_origin,
            term_basis=term_basis,
            snapshot_sha256=recorded_sha,
        )
        for sym in req_symbols
    ]
    margin_schedules = {
        sym: _parse_venue_margin_schedule(
            sym,
            raw_brackets[sym],
            source_origin=source_origin,
            snapshot_sha256=recorded_sha,
        )
        for sym in req_symbols
    }
    return MarketRuleSchedule(rules), margin_schedules


__all__ = [
    "APPROX_FILTER_SPECS",
    "VENUE_RULES_V1_PRECISION_STATUS",
    "VENUE_RULES_V1_SCHEMA_VERSION",
    "build_approximate_market_rules",
    "build_default_venue_registry",
    "build_scenario_margin_schedules",
    "load_venue_rules_v1_schedule",
]
