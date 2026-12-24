"""Unified Binance USD-M venue rules & margin bracket snapshot (VENUE_RULES_V1).

100% pure Python stdlib (zero third-party imports, zero binary floats, zero network calls).
Implements:
  - Frozen Decimal dataclasses: ``MarginBracketTier``, ``SymbolMarginBracketSpec``,
    and ``VenueRulesSnapshot``.
  - Fail-closed ``parse_leverage_bracket_fixture`` validating contiguous non-overlapping
    ``[notional_floor, notional_cap]`` tiers and ``0 < maint_margin_ratio < 1/initial_leverage <= 1``.
  - ``resolve_margin_tier(spec, notional_usdt) -> (init_margin_rate, maint_margin_ratio, cum_maint_amount)``.
  - ``save_venue_rules_snapshot`` / ``load_venue_rules_snapshot`` with fail-closed SHA-256 verification.
  - ``diff_filters_against_baseline`` against ``PINNED_PROXY_TERMINAL_FILTERS``.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .contracts import (
    ONE,
    ZERO,
    ExecLabError,
    FilterResolutionError,
    TermBasis,
    canonical_json,
    decimal_to_str,
    exact_decimal,
    parse_decimal,
    sha256_canonical,
    validate_utc_ms,
)
from .filters import (
    PINNED_PROXY_TERMINAL_FILTERS,
    EffectiveFilterSpec,
    LotFilterGrid,
)

VENUE_RULES_SCHEMA_VERSION = "VENUE_RULES_V1"
VENUE_RULES_DIFF_SCHEMA_VERSION = "VENUE_RULES_DIFF_V1"
BASELINE_DIFF_FIELDS: tuple[str, ...] = (
    "tick_size",
    "lot_step",
    "min_qty",
    "max_qty",
    "min_notional",
)


def _reject_json_float(token: str) -> Any:
    raise FilterResolutionError(f"Binary JSON float literal forbidden in VENUE_RULES_V1: {token!r}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise FilterResolutionError(
                f"Duplicate JSON key forbidden in VENUE_RULES_V1: {key!r}"
            )
        obj[key] = val
    return obj


@exact_decimal
def _check_boundary_continuity(sym: str, curr: MarginBracketTier, nxt: MarginBracketTier) -> None:
    boundary = curr.notional_cap
    mm_left = boundary * curr.maint_margin_ratio - curr.cum_maint_amount
    mm_right = boundary * nxt.maint_margin_ratio - nxt.cum_maint_amount
    if mm_left <= ZERO:
        raise FilterResolutionError(
            f"Symbol {sym} non-positive maintenance margin {mm_left} at boundary {boundary}"
        )
    if abs(mm_left - mm_right) > Decimal("1e-8"):
        raise FilterResolutionError(
            f"Symbol {sym} maintenance margin discontinuity at {boundary}: "
            f"left={mm_left}, right={mm_right}"
        )


def _require_non_empty_str(value: Any, *, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise FilterResolutionError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _parse_positive_int(value: Any, *, name: str) -> int:
    if type(value) is not int or value < 1:
        raise FilterResolutionError(f"{name} must be a positive int, got {value!r}")
    return value


def _parse_bracket_decimal(value: Any, *, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise FilterResolutionError(f"{name} rejects {type(value).__name__}: {value!r}")
    try:
        return parse_decimal(value, name=name)
    except ExecLabError as exc:
        raise FilterResolutionError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class MarginBracketTier:
    """Single contiguous Binance USD-M leverage/margin bracket tier."""

    bracket: int
    initial_leverage: Decimal
    notional_floor: Decimal
    notional_cap: Decimal
    maint_margin_ratio: Decimal
    cum_maint_amount: Decimal

    def __post_init__(self) -> None:
        bracket = _parse_positive_int(self.bracket, name="bracket")
        init_lev = _parse_bracket_decimal(self.initial_leverage, name="initial_leverage")
        floor = _parse_bracket_decimal(self.notional_floor, name="notional_floor")
        cap = _parse_bracket_decimal(self.notional_cap, name="notional_cap")
        mmr = _parse_bracket_decimal(self.maint_margin_ratio, name="maint_margin_ratio")
        cum = _parse_bracket_decimal(self.cum_maint_amount, name="cum_maint_amount")

        if floor < ZERO:
            raise FilterResolutionError(f"notional_floor must be >= 0, got {floor}")
        if cap <= floor:
            raise FilterResolutionError(
                f"notional_cap ({cap}) must exceed notional_floor ({floor})"
            )
        if init_lev < ONE:
            raise FilterResolutionError(
                f"initial_leverage must be >= 1 so 1/initial_leverage <= 1, got {init_lev}"
            )
        if cum < ZERO:
            raise FilterResolutionError(f"cum_maint_amount must be >= 0, got {cum}")

        init_margin_rate = self._compute_imr(init_lev)
        if not (ZERO < mmr < init_margin_rate <= ONE):
            raise FilterResolutionError(
                f"Margin ratio invariant violated for bracket {bracket}: "
                f"expected 0 < maint_margin_ratio ({mmr}) < init_margin_rate ({init_margin_rate}) <= 1"
            )

        object.__setattr__(self, "bracket", bracket)
        object.__setattr__(self, "initial_leverage", init_lev)
        object.__setattr__(self, "notional_floor", floor)
        object.__setattr__(self, "notional_cap", cap)
        object.__setattr__(self, "maint_margin_ratio", mmr)
        object.__setattr__(self, "cum_maint_amount", cum)

    @staticmethod
    @exact_decimal
    def _compute_imr(init_lev: Decimal) -> Decimal:
        return ONE / init_lev

    @property
    @exact_decimal
    def initial_margin_rate(self) -> Decimal:
        return ONE / self.initial_leverage

    def as_dict(self) -> dict[str, Any]:
        return {
            "bracket": self.bracket,
            "initial_leverage": decimal_to_str(self.initial_leverage),
            "notional_floor": decimal_to_str(self.notional_floor),
            "notional_cap": decimal_to_str(self.notional_cap),
            "maint_margin_ratio": decimal_to_str(self.maint_margin_ratio),
            "cum_maint_amount": decimal_to_str(self.cum_maint_amount),
        }


@dataclass(frozen=True, slots=True)
class SymbolMarginBracketSpec:
    """Validated contiguous non-overlapping margin bracket table for one symbol."""

    symbol: str
    snapshot_ms: int
    term_basis: TermBasis
    tiers: tuple[MarginBracketTier, ...]
    source_note: str = "offline /fapi/v1/leverageBracket fixture"

    def __post_init__(self) -> None:
        sym = _require_non_empty_str(self.symbol, name="symbol")
        try:
            validate_utc_ms(self.snapshot_ms, name="snapshot_ms")
        except ExecLabError as exc:
            raise FilterResolutionError(str(exc)) from exc
        if not isinstance(self.term_basis, TermBasis):
            raise FilterResolutionError(f"term_basis must be TermBasis, got {self.term_basis!r}")
        if not isinstance(self.tiers, tuple) or not self.tiers:
            raise FilterResolutionError(f"Symbol {sym} requires non-empty tuple of tiers")
        for tier in self.tiers:
            if not isinstance(tier, MarginBracketTier):
                raise FilterResolutionError(
                    f"Symbol {sym} tier must be MarginBracketTier, got {type(tier).__name__}"
                )

        seen_brackets: set[int] = set()
        seen_floors: set[Decimal] = set()
        for tier in self.tiers:
            if tier.bracket in seen_brackets:
                raise FilterResolutionError(
                    f"Symbol {sym} contains duplicate bracket id {tier.bracket}"
                )
            seen_brackets.add(tier.bracket)
            if tier.notional_floor in seen_floors:
                raise FilterResolutionError(
                    f"Symbol {sym} contains duplicate notional_floor {tier.notional_floor}"
                )
            seen_floors.add(tier.notional_floor)

        by_bracket = tuple(sorted(self.tiers, key=lambda t: t.bracket))
        by_floor = tuple(sorted(self.tiers, key=lambda t: t.notional_floor))
        if by_bracket != by_floor:
            raise FilterResolutionError(
                f"Symbol {sym} bracket ordering disagrees with notional_floor ordering"
            )
        if by_bracket[0].notional_floor != ZERO:
            raise FilterResolutionError(
                f"Symbol {sym} first margin bracket must start at notional_floor=0, "
                f"got {by_bracket[0].notional_floor}"
            )
        if by_bracket[0].cum_maint_amount != ZERO:
            raise FilterResolutionError(
                f"Symbol {sym} first margin bracket must have cum_maint_amount=0, "
                f"got {by_bracket[0].cum_maint_amount}"
            )
        for idx in range(len(by_bracket) - 1):
            curr = by_bracket[idx]
            nxt = by_bracket[idx + 1]
            if curr.notional_cap != nxt.notional_floor:
                kind = "gap" if curr.notional_cap < nxt.notional_floor else "overlap"
                raise FilterResolutionError(
                    f"Symbol {sym} margin bracket {kind} between tier {curr.bracket} "
                    f"(cap={curr.notional_cap}) and tier {nxt.bracket} (floor={nxt.notional_floor})"
                )
            if nxt.initial_leverage > curr.initial_leverage:
                raise FilterResolutionError(
                    f"Symbol {sym} margin bracket initial_leverage increased from tier {curr.bracket} "
                    f"({curr.initial_leverage}) to tier {nxt.bracket} ({nxt.initial_leverage})"
                )
            if nxt.maint_margin_ratio < curr.maint_margin_ratio:
                raise FilterResolutionError(
                    f"Symbol {sym} margin bracket maint_margin_ratio decreased from tier {curr.bracket} "
                    f"({curr.maint_margin_ratio}) to tier {nxt.bracket} ({nxt.maint_margin_ratio})"
                )
            if nxt.cum_maint_amount < curr.cum_maint_amount:
                raise FilterResolutionError(
                    f"Symbol {sym} margin bracket cum_maint_amount decreased from tier {curr.bracket} "
                    f"({curr.cum_maint_amount}) to tier {nxt.bracket} ({nxt.cum_maint_amount})"
                )
            _check_boundary_continuity(sym, curr, nxt)

        if type(self.source_note) is not str:
            raise FilterResolutionError("source_note must be str")

        object.__setattr__(self, "symbol", sym)
        object.__setattr__(self, "tiers", by_bracket)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "snapshot_ms": self.snapshot_ms,
            "term_basis": self.term_basis.value,
            "tiers": [t.as_dict() for t in self.tiers],
            "source_note": self.source_note,
        }


def _filter_spec_to_dict(spec: EffectiveFilterSpec) -> dict[str, Any]:
    def _grid_dict(grid: LotFilterGrid | None) -> dict[str, str] | None:
        if grid is None:
            return None
        return {
            "min_qty": decimal_to_str(grid.min_qty),
            "max_qty": decimal_to_str(grid.max_qty),
            "step_size": decimal_to_str(grid.step_size),
        }

    return {
        "symbol": spec.symbol,
        "effective_from_ms": spec.effective_from_ms,
        "effective_to_ms": spec.effective_to_ms,
        "tick_size": decimal_to_str(spec.tick_size),
        "lot_step": decimal_to_str(spec.lot_step),
        "min_qty": decimal_to_str(spec.min_qty),
        "max_qty": decimal_to_str(spec.max_qty),
        "min_notional": decimal_to_str(spec.min_notional),
        "maker_fee_bps": decimal_to_str(spec.maker_fee_bps),
        "taker_fee_bps": decimal_to_str(spec.taker_fee_bps),
        "funding_interval_hours": spec.funding_interval_hours,
        "term_basis": spec.term_basis.value,
        "filter_version": spec.filter_version,
        "source_note": spec.source_note,
        "lot_size_grid": _grid_dict(spec.lot_size_grid),
        "market_lot_size_grid": _grid_dict(spec.market_lot_size_grid),
    }


def _filter_spec_from_dict(raw: Any, *, expected_symbol: str | None = None) -> EffectiveFilterSpec:
    if not isinstance(raw, Mapping):
        raise FilterResolutionError("Filter entry must be a mapping")
    sym = _require_non_empty_str(raw.get("symbol"), name="filter.symbol")
    if expected_symbol is not None and sym != expected_symbol:
        raise FilterResolutionError(
            f"Filter symbol key mismatch: key={expected_symbol!r}, symbol={sym!r}"
        )

    def _parse_grid(grid_raw: Any, name: str) -> LotFilterGrid | None:
        if grid_raw is None:
            return None
        if not isinstance(grid_raw, Mapping):
            raise FilterResolutionError(f"{sym} {name} must be a mapping or null")
        return LotFilterGrid(
            min_qty=_parse_bracket_decimal(grid_raw.get("min_qty"), name=f"{sym}.{name}.min_qty"),
            max_qty=_parse_bracket_decimal(grid_raw.get("max_qty"), name=f"{sym}.{name}.max_qty"),
            step_size=_parse_bracket_decimal(
                grid_raw.get("step_size"), name=f"{sym}.{name}.step_size"
            ),
        )

    try:
        term_basis = TermBasis(raw["term_basis"])
    except (KeyError, ValueError) as exc:
        raise FilterResolutionError(f"{sym} invalid or missing term_basis") from exc

    funding_hours = raw.get("funding_interval_hours")
    if type(funding_hours) is not int:
        raise FilterResolutionError(f"{sym} funding_interval_hours must be int")

    return EffectiveFilterSpec(
        symbol=sym,
        effective_from_ms=raw.get("effective_from_ms"),  # type: ignore[arg-type]
        effective_to_ms=raw.get("effective_to_ms"),
        tick_size=_parse_bracket_decimal(raw.get("tick_size"), name=f"{sym}.tick_size"),
        lot_step=_parse_bracket_decimal(raw.get("lot_step"), name=f"{sym}.lot_step"),
        min_qty=_parse_bracket_decimal(raw.get("min_qty"), name=f"{sym}.min_qty"),
        max_qty=_parse_bracket_decimal(raw.get("max_qty"), name=f"{sym}.max_qty"),
        min_notional=_parse_bracket_decimal(raw.get("min_notional"), name=f"{sym}.min_notional"),
        maker_fee_bps=_parse_bracket_decimal(raw.get("maker_fee_bps"), name=f"{sym}.maker_fee_bps"),
        taker_fee_bps=_parse_bracket_decimal(raw.get("taker_fee_bps"), name=f"{sym}.taker_fee_bps"),
        funding_interval_hours=funding_hours,
        term_basis=term_basis,
        filter_version=_require_non_empty_str(
            raw.get("filter_version"), name=f"{sym}.filter_version"
        ),
        source_note=_require_non_empty_str(raw.get("source_note"), name=f"{sym}.source_note"),
        lot_size_grid=_parse_grid(raw.get("lot_size_grid"), "lot_size_grid"),
        market_lot_size_grid=_parse_grid(raw.get("market_lot_size_grid"), "market_lot_size_grid"),
    )


def _bracket_spec_from_dict(
    raw: Any, *, expected_symbol: str | None = None
) -> SymbolMarginBracketSpec:
    if not isinstance(raw, Mapping):
        raise FilterResolutionError("Margin bracket spec must be a mapping")
    sym = _require_non_empty_str(raw.get("symbol"), name="margin_bracket.symbol")
    if expected_symbol is not None and sym != expected_symbol:
        raise FilterResolutionError(
            f"Margin bracket symbol key mismatch: key={expected_symbol!r}, symbol={sym!r}"
        )
    try:
        term_basis = TermBasis(raw["term_basis"])
    except (KeyError, ValueError) as exc:
        raise FilterResolutionError(f"{sym} invalid or missing margin bracket term_basis") from exc
    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, (list, tuple)) or not raw_tiers:
        raise FilterResolutionError(f"{sym} margin bracket 'tiers' must be a non-empty list")
    tiers: list[MarginBracketTier] = []
    for item in raw_tiers:
        if not isinstance(item, Mapping):
            raise FilterResolutionError(f"{sym} margin bracket tier must be a mapping")
        tiers.append(
            MarginBracketTier(
                bracket=item.get("bracket"),  # type: ignore[arg-type]
                initial_leverage=item.get("initial_leverage"),  # type: ignore[arg-type]
                notional_floor=item.get("notional_floor"),  # type: ignore[arg-type]
                notional_cap=item.get("notional_cap"),  # type: ignore[arg-type]
                maint_margin_ratio=item.get("maint_margin_ratio"),  # type: ignore[arg-type]
                cum_maint_amount=item.get("cum_maint_amount"),  # type: ignore[arg-type]
            )
        )
    source_note = raw.get("source_note", "")
    if type(source_note) is not str:
        raise FilterResolutionError(f"{sym} margin bracket source_note must be str")
    return SymbolMarginBracketSpec(
        symbol=sym,
        snapshot_ms=raw.get("snapshot_ms"),  # type: ignore[arg-type]
        term_basis=term_basis,
        tiers=tuple(tiers),
        source_note=source_note,
    )


@dataclass(frozen=True, slots=True)
class VenueRulesSnapshot:
    """Sealed VENUE_RULES_V1 snapshot combining exchange filters and optional margin brackets."""

    snapshot_ms: int
    source_origin: str
    term_basis: TermBasis
    filters: Mapping[str, EffectiveFilterSpec]
    margin_brackets: Mapping[str, SymbolMarginBracketSpec] = field(
        default_factory=lambda: MappingProxyType({})
    )
    schema_version: str = VENUE_RULES_SCHEMA_VERSION
    snapshot_sha256: str = ""

    def __post_init__(self) -> None:
        if self.schema_version != VENUE_RULES_SCHEMA_VERSION:
            raise FilterResolutionError(
                f"Unsupported schema_version: {self.schema_version!r} "
                f"(expected {VENUE_RULES_SCHEMA_VERSION!r})"
            )
        try:
            validate_utc_ms(self.snapshot_ms, name="snapshot_ms")
        except ExecLabError as exc:
            raise FilterResolutionError(str(exc)) from exc
        origin = _require_non_empty_str(self.source_origin, name="source_origin")
        if not isinstance(self.term_basis, TermBasis):
            raise FilterResolutionError(f"term_basis must be TermBasis, got {self.term_basis!r}")
        if not isinstance(self.filters, Mapping) or not self.filters:
            raise FilterResolutionError("VenueRulesSnapshot.filters must be a non-empty mapping")
        if not isinstance(self.margin_brackets, Mapping):
            raise FilterResolutionError("VenueRulesSnapshot.margin_brackets must be a mapping")

        clean_filters: dict[str, EffectiveFilterSpec] = {}
        for key in sorted(self.filters):
            spec = self.filters[key]
            if not isinstance(spec, EffectiveFilterSpec):
                raise FilterResolutionError(
                    f"Filter entry {key!r} must be EffectiveFilterSpec, got {type(spec).__name__}"
                )
            if key != spec.symbol:
                raise FilterResolutionError(
                    f"Filter key mismatch: key={key!r}, spec.symbol={spec.symbol!r}"
                )
            clean_filters[key] = spec

        clean_brackets: dict[str, SymbolMarginBracketSpec] = {}
        for key in sorted(self.margin_brackets):
            bracket = self.margin_brackets[key]
            if not isinstance(bracket, SymbolMarginBracketSpec):
                raise FilterResolutionError(
                    f"Bracket entry {key!r} must be SymbolMarginBracketSpec, "
                    f"got {type(bracket).__name__}"
                )
            if key != bracket.symbol:
                raise FilterResolutionError(
                    f"Bracket key mismatch: key={key!r}, spec.symbol={bracket.symbol!r}"
                )
            clean_brackets[key] = bracket

        object.__setattr__(self, "source_origin", origin)
        object.__setattr__(self, "filters", MappingProxyType(clean_filters))
        object.__setattr__(self, "margin_brackets", MappingProxyType(clean_brackets))

        expected_sha = sha256_canonical(self.payload_dict())
        if not self.snapshot_sha256:
            object.__setattr__(self, "snapshot_sha256", expected_sha)
        elif self.snapshot_sha256 != expected_sha:
            raise FilterResolutionError(
                f"snapshot_sha256 mismatch: expected {expected_sha}, got {self.snapshot_sha256}"
            )

    def payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot_ms": self.snapshot_ms,
            "source_origin": self.source_origin,
            "term_basis": self.term_basis.value,
            "filters": {sym: _filter_spec_to_dict(spec) for sym, spec in sorted(self.filters.items())},
            "margin_brackets": {
                sym: spec.as_dict() for sym, spec in sorted(self.margin_brackets.items())
            },
        }

    def as_dict(self) -> dict[str, Any]:
        data = self.payload_dict()
        data["snapshot_sha256"] = self.snapshot_sha256
        return data


def parse_leverage_bracket_fixture(
    payload: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | Mapping[str, Any],
    *,
    snapshot_ms: int,
    symbols_filter: frozenset[str] | None = None,
    term_basis: TermBasis = TermBasis.VERIFIED_EXCHANGE_SPEC,
    source_note: str = "offline /fapi/v1/leverageBracket fixture",
) -> dict[str, SymbolMarginBracketSpec]:
    """Parse an offline ``/fapi/v1/leverageBracket`` fixture with fail-closed validation.

    Accepts Binance's top-level JSON list ``[{"symbol": ..., "brackets": [...]}, ...]`` or a
    mapping containing ``{"symbols": [...]}``. Rejects binary floats, duplicate symbols,
    duplicate brackets, gaps, overlaps, non-zero opening floors, and invalid margin ratios.
    """
    try:
        validate_utc_ms(snapshot_ms, name="snapshot_ms")
    except ExecLabError as exc:
        raise FilterResolutionError(str(exc)) from exc
    if not isinstance(term_basis, TermBasis):
        raise FilterResolutionError(f"term_basis must be TermBasis, got {term_basis!r}")

    if isinstance(payload, Mapping):
        if "symbols" not in payload:
            raise FilterResolutionError(
                "leverageBracket mapping fixture must contain top-level 'symbols' list"
            )
        raw_symbols = payload["symbols"]
    elif isinstance(payload, (list, tuple)):
        raw_symbols = payload
    else:
        raise FilterResolutionError(
            "leverageBracket fixture must be a list of symbol objects or {'symbols': [...]}"
        )

    if not isinstance(raw_symbols, (list, tuple)) or not raw_symbols:
        raise FilterResolutionError("leverageBracket fixture symbol list must be non-empty")

    resolved: dict[str, SymbolMarginBracketSpec] = {}
    seen_symbols: set[str] = set()
    for entry in raw_symbols:
        if not isinstance(entry, Mapping):
            raise FilterResolutionError("Malformed symbol entry in leverageBracket fixture")
        sym = _require_non_empty_str(entry.get("symbol"), name="leverageBracket.symbol")
        if sym in seen_symbols:
            raise FilterResolutionError(f"Duplicate symbol {sym!r} in leverageBracket fixture")
        seen_symbols.add(sym)
        if symbols_filter is not None and sym not in symbols_filter:
            continue

        raw_brackets = entry.get("brackets")
        if not isinstance(raw_brackets, (list, tuple)) or not raw_brackets:
            raise FilterResolutionError(
                f"Symbol {sym} missing non-empty 'brackets' list in leverageBracket fixture"
            )

        tiers: list[MarginBracketTier] = []
        for raw_tier in raw_brackets:
            if not isinstance(raw_tier, Mapping):
                raise FilterResolutionError(f"Symbol {sym} contains malformed bracket entry")
            for req_key in (
                "bracket",
                "initialLeverage",
                "notionalCap",
                "notionalFloor",
                "maintMarginRatio",
                "cum",
            ):
                if req_key not in raw_tier:
                    raise FilterResolutionError(
                        f"Symbol {sym} bracket missing required field {req_key!r}"
                    )
            tiers.append(
                MarginBracketTier(
                    bracket=raw_tier["bracket"],  # type: ignore[arg-type]
                    initial_leverage=raw_tier["initialLeverage"],  # type: ignore[arg-type]
                    notional_floor=raw_tier["notionalFloor"],  # type: ignore[arg-type]
                    notional_cap=raw_tier["notionalCap"],  # type: ignore[arg-type]
                    maint_margin_ratio=raw_tier["maintMarginRatio"],  # type: ignore[arg-type]
                    cum_maint_amount=raw_tier["cum"],  # type: ignore[arg-type]
                )
            )

        resolved[sym] = SymbolMarginBracketSpec(
            symbol=sym,
            snapshot_ms=snapshot_ms,
            term_basis=term_basis,
            tiers=tuple(tiers),
            source_note=source_note,
        )

    if symbols_filter is not None:
        missing = sorted(symbols_filter - set(resolved))
        if missing:
            raise FilterResolutionError(
                f"leverageBracket fixture missing requested symbols: {missing}"
            )
    if not resolved:
        raise FilterResolutionError("leverageBracket fixture resolved zero symbols")
    return resolved


@exact_decimal
def resolve_margin_tier(
    spec: SymbolMarginBracketSpec,
    notional_usdt: Decimal | int | str,
) -> tuple[Decimal, Decimal, Decimal]:
    """Resolve ``(init_margin_rate, maint_margin_ratio, cum_maint_amount)`` for a notional.

    Uses half-open ``[floor, cap)`` on non-final tiers and closed ``[floor, cap]`` on the final
    tier; fails closed with ``FilterResolutionError`` for negative or out-of-range notionals.
    """
    if not isinstance(spec, SymbolMarginBracketSpec):
        raise FilterResolutionError(
            f"spec must be SymbolMarginBracketSpec, got {type(spec).__name__}"
        )
    notional = _parse_bracket_decimal(notional_usdt, name="notional_usdt")
    if notional < ZERO:
        raise FilterResolutionError(f"notional_usdt must be >= 0, got {notional}")

    last_idx = len(spec.tiers) - 1
    for idx, tier in enumerate(spec.tiers):
        in_tier = (
            tier.notional_floor <= notional <= tier.notional_cap
            if idx == last_idx
            else tier.notional_floor <= notional < tier.notional_cap
        )
        if in_tier:
            return (tier.initial_margin_rate, tier.maint_margin_ratio, tier.cum_maint_amount)

    raise FilterResolutionError(
        f"Notional {notional} exceeds maximum margin bracket cap "
        f"({spec.tiers[-1].notional_cap}) for {spec.symbol}"
    )


def save_venue_rules_snapshot(snapshot: VenueRulesSnapshot, path: str | Path) -> str:
    """Atomically write a sealed ``VENUE_RULES_V1`` JSON snapshot and return its SHA-256."""
    if not isinstance(snapshot, VenueRulesSnapshot):
        raise FilterResolutionError(
            f"snapshot must be VenueRulesSnapshot, got {type(snapshot).__name__}"
        )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = (canonical_json(snapshot.as_dict()) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return snapshot.snapshot_sha256


def load_venue_rules_snapshot(path: str | Path) -> VenueRulesSnapshot:
    """Load and fail-closed verify a sealed ``VENUE_RULES_V1`` JSON snapshot."""
    target = Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise FilterResolutionError(f"Failed to read venue rules snapshot {target}: {exc}") from exc
    try:
        data = json.loads(
            raw_text,
            parse_float=_reject_json_float,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except FilterResolutionError:
        raise
    except (ValueError, TypeError) as exc:
        raise FilterResolutionError(f"Invalid JSON in venue rules snapshot {target}: {exc}") from exc

    if not isinstance(data, Mapping):
        raise FilterResolutionError("Venue rules snapshot JSON must be an object")
    schema_version = data.get("schema_version")
    if schema_version != VENUE_RULES_SCHEMA_VERSION:
        raise FilterResolutionError(
            f"Unsupported venue rules schema_version: {schema_version!r} "
            f"(expected {VENUE_RULES_SCHEMA_VERSION!r})"
        )
    recorded_sha = data.get("snapshot_sha256")
    if type(recorded_sha) is not str or not recorded_sha:
        raise FilterResolutionError("Venue rules snapshot missing 'snapshot_sha256'")

    unsigned_payload = {k: v for k, v in data.items() if k != "snapshot_sha256"}
    computed_sha = sha256_canonical(unsigned_payload)
    if recorded_sha != computed_sha:
        raise FilterResolutionError(
            f"snapshot_sha256 verification failed: recorded={recorded_sha}, computed={computed_sha}"
        )

    try:
        term_basis = TermBasis(data["term_basis"])
    except (KeyError, ValueError) as exc:
        raise FilterResolutionError("Venue rules snapshot invalid or missing term_basis") from exc

    raw_filters = data.get("filters")
    if not isinstance(raw_filters, Mapping) or not raw_filters:
        raise FilterResolutionError("Venue rules snapshot missing non-empty 'filters' mapping")
    filters = {
        sym: _filter_spec_from_dict(spec_raw, expected_symbol=sym)
        for sym, spec_raw in sorted(raw_filters.items())
    }

    raw_brackets = data.get("margin_brackets", {})
    if not isinstance(raw_brackets, Mapping):
        raise FilterResolutionError("Venue rules snapshot 'margin_brackets' must be a mapping")
    margin_brackets = {
        sym: _bracket_spec_from_dict(bracket_raw, expected_symbol=sym)
        for sym, bracket_raw in sorted(raw_brackets.items())
    }

    return VenueRulesSnapshot(
        snapshot_ms=data.get("snapshot_ms"),  # type: ignore[arg-type]
        source_origin=_require_non_empty_str(data.get("source_origin"), name="source_origin"),
        term_basis=term_basis,
        filters=filters,
        margin_brackets=margin_brackets,
        schema_version=schema_version,
        snapshot_sha256=recorded_sha,
    )


def diff_filters_against_baseline(
    snapshot: VenueRulesSnapshot,
    baseline: Mapping[str, EffectiveFilterSpec] = PINNED_PROXY_TERMINAL_FILTERS,
) -> dict[str, Any]:
    """Return structured per-symbol/per-field filter diffs against a baseline map."""
    if not isinstance(snapshot, VenueRulesSnapshot):
        raise FilterResolutionError(
            f"snapshot must be VenueRulesSnapshot, got {type(snapshot).__name__}"
        )
    if not isinstance(baseline, Mapping):
        raise FilterResolutionError("baseline must be a mapping of symbol -> EffectiveFilterSpec")

    snap_syms = set(snapshot.filters)
    base_syms = set(baseline)
    added_symbols = sorted(snap_syms - base_syms)
    removed_symbols = sorted(base_syms - snap_syms)
    common_symbols = sorted(snap_syms & base_syms)

    diffs: dict[str, dict[str, dict[str, str]]] = {}
    changed_symbols: list[str] = []
    for sym in common_symbols:
        snap_spec = snapshot.filters[sym]
        base_spec = baseline[sym]
        field_diffs: dict[str, dict[str, str]] = {}
        for field_name in BASELINE_DIFF_FIELDS:
            base_val: Decimal = getattr(base_spec, field_name)
            snap_val: Decimal = getattr(snap_spec, field_name)
            if base_val != snap_val:
                field_diffs[field_name] = {
                    "baseline": decimal_to_str(base_val),
                    "snapshot": decimal_to_str(snap_val),
                }
        if field_diffs:
            changed_symbols.append(sym)
            diffs[sym] = field_diffs

    return {
        "schema_version": VENUE_RULES_DIFF_SCHEMA_VERSION,
        "snapshot_sha256": snapshot.snapshot_sha256,
        "snapshot_ms": snapshot.snapshot_ms,
        "fields_checked": list(BASELINE_DIFF_FIELDS),
        "has_diff": bool(added_symbols or removed_symbols or changed_symbols),
        "baseline_symbols": sorted(base_syms),
        "snapshot_symbols": sorted(snap_syms),
        "added_symbols": added_symbols,
        "removed_symbols": removed_symbols,
        "changed_symbols": changed_symbols,
        "diffs": diffs,
    }
