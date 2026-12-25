"""Small-account sizing, effective-dated filters & LOT_SIZE ∩ MARKET_LOT_SIZE engine (Spec 3.5).

100% pure Python stdlib (zero network calls, zero third-party imports).
Implements:
  - Pinned ``25e8a76`` ``PROXY_ASSUMPTION`` terminal filters for BTCUSDT, ETHUSDT, SOLUSDT.
  - Explicit ``BTCUSDT_MIN_NOTIONAL_100`` sensitivity fixture (clearly tagged non-verified).
  - Effective-dated historical filter resolution (prevents leaking ``2025-12`` SOL tick backward).
  - Offline ``/fapi/v1/exchangeInfo`` JSON fixture parser with exact integer-scaled
    ``LOT_SIZE`` ∩ ``MARKET_LOT_SIZE`` offset-grid & LCM step intersection.
  - Exact Decimal ``ROUND_FLOOR`` sizing with ordered fail-closed reject codes:
    ``FILTER_UNAVAILABLE -> INVALID_STOP -> BELOW_MIN_QTY -> BELOW_MIN_NOTIONAL ->
      RISK_BREACH -> LEVERAGE_BREACH -> MARGIN_REJECT -> LOT_DISTORTION_REJECT``.
  - Complete small-account feasibility matrix (``$70 / $200 / $500 / $800 / $1,000 / $2,000``).
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType
from typing import Any

from .contracts import (
    BPS_SCALE,
    DEV_START_MS,
    ONE,
    ZERO,
    AdmissionStatus,
    FilterResolutionError,
    RejectCode,
    TermBasis,
    exact_decimal,
    parse_decimal,
    validate_utc_ms,
)

# ---------------------------------------------------------------------------
# Constants & SOLUSDT Effective-Dated Boundaries (matching 25e8a76 / s2_mech_contracts)
# ---------------------------------------------------------------------------

PINNED_FILTER_COMMIT = "25e8a76"
DEFAULT_MAX_LOT_DISTORTION = Decimal("0.25")
DEFAULT_MAX_GROSS_LEVERAGE = Decimal("5")
DEFAULT_SLEEVE_A_GROSS_CAP = Decimal("0.075")
DEFAULT_COMBINED_AB_GROSS_CAP = Decimal("0.10")
DEFAULT_INITIAL_MARGIN_RATE = Decimal("0.10")

SOL_TICK_T1_MS: int = 1_643_673_600_000  # 2022-02-01T00:00:00Z (0.001 -> 0.01)
SOL_TICK_T2_MS: int = 1_667_260_800_000  # 2022-11-01T00:00:00Z (0.01 -> 0.001)
SOL_TICK_T3_MS: int = 1_764_547_200_000  # 2025-12-01T00:00:00Z (0.001 -> 0.01)

DEFAULT_MAX_QTY = Decimal("1000000")

# ---------------------------------------------------------------------------
# Lot Grid & Exact Intersection Mathematics
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LotFilterGrid:
    """Single quantity filter grid: ``q = min_qty + k * step_size``, ``min_qty <= q <= max_qty``."""

    min_qty: Decimal
    max_qty: Decimal
    step_size: Decimal

    def __post_init__(self) -> None:
        mn = parse_decimal(self.min_qty, name="min_qty")
        mx = parse_decimal(self.max_qty, name="max_qty")
        st = parse_decimal(self.step_size, name="step_size")
        if mn <= ZERO or st <= ZERO or mx < mn:
            raise FilterResolutionError(
                f"Invalid LotFilterGrid: min_qty={mn}, max_qty={mx}, step_size={st}"
            )
        object.__setattr__(self, "min_qty", mn)
        object.__setattr__(self, "max_qty", mx)
        object.__setattr__(self, "step_size", st)

    @exact_decimal
    def contains(self, qty: Decimal) -> bool:
        """Return True iff ``qty`` lies strictly on this offset grid within ``[min_qty, max_qty]``."""
        q = parse_decimal(qty, name="qty")
        if q < self.min_qty or q > self.max_qty:
            return False
        diff = q - self.min_qty
        return (diff % self.step_size) == ZERO


def _decimal_places(value: Decimal) -> int:
    """Return number of fractional digits needed to represent ``value`` as an exact integer."""
    norm = value.normalize()
    exp = norm.as_tuple().exponent
    if not isinstance(exp, int):
        raise FilterResolutionError(f"Non-finite Decimal in filter grid: {value!r}")
    return max(0, -exp)


def _scale_to_int(value: Decimal, scale: int) -> int:
    scaled = value * (Decimal(10) ** scale)
    rounded = scaled.to_integral_value()
    if scaled != rounded:
        raise FilterResolutionError(f"Failed exact integer scaling for {value!r} at scale {scale}")
    return int(rounded)


def _egcd(a: int, b: int) -> tuple[int, int, int]:
    """Extended Euclidean algorithm returning ``(g, x, y)`` with ``a*x + b*y == g``."""
    old_r, r = a, b
    old_s, s = 1, 0
    old_t, t = 0, 1
    while r != 0:
        q = old_r // r
        old_r, r = r, old_r - q * r
        old_s, s = s, old_s - q * s
        old_t, t = t, old_t - q * t
    return old_r, old_s, old_t


@exact_decimal
def intersect_lot_grids(lot_size: LotFilterGrid, market_lot_size: LotFilterGrid) -> LotFilterGrid:
    """Compute exact intersection ``LOT_SIZE ∩ MARKET_LOT_SIZE`` via integer-scaled LCM & CRT.

    Solves ``q ≡ min_qty_1 (mod step_1)`` AND ``q ≡ min_qty_2 (mod step_2)`` inside
    ``[max(min_qty_1, min_qty_2), min(max_qty_1, max_qty_2)]``.
    Fails closed with ``FilterResolutionError`` if the overlap interval is empty or the
    two offset grids never coincide.
    """
    vals = (
        lot_size.min_qty,
        lot_size.max_qty,
        lot_size.step_size,
        market_lot_size.min_qty,
        market_lot_size.max_qty,
        market_lot_size.step_size,
    )
    scale = max(_decimal_places(v) for v in vals)
    a1, b1, s1 = (_scale_to_int(v, scale) for v in vals[:3])
    a2, b2, s2 = (_scale_to_int(v, scale) for v in vals[3:])

    lower = max(a1, a2)
    upper = min(b1, b2)
    if lower > upper:
        raise FilterResolutionError(
            f"Incompatible LOT_SIZE and MARKET_LOT_SIZE bounds: [{lower}, {upper}] is empty"
        )

    g, x, _ = _egcd(s1, s2)
    diff = a2 - a1
    if diff % g != 0:
        raise FilterResolutionError(
            "Incompatible LOT_SIZE and MARKET_LOT_SIZE offset grids: "
            f"(min2 - min1)={diff} is not divisible by gcd(step1, step2)={g}"
        )

    common_step_int = (s1 // g) * s2
    k1 = ((diff // g) * x) % (s2 // g)
    q0 = a1 + s1 * k1
    # Smallest grid point >= lower
    q_min_int = lower + ((q0 - lower) % common_step_int)
    if q_min_int > upper:
        raise FilterResolutionError(
            "No common LOT_SIZE ∩ MARKET_LOT_SIZE grid point exists within overlap interval"
        )
    q_max_int = q_min_int + ((upper - q_min_int) // common_step_int) * common_step_int

    # Defensive verification of grid membership on both input filters
    if (q_min_int - a1) % s1 != 0 or (q_min_int - a2) % s2 != 0:
        raise FilterResolutionError("Intersection arithmetic verification failed for q_min")
    if (q_max_int - a1) % s1 != 0 or (q_max_int - a2) % s2 != 0:
        raise FilterResolutionError("Intersection arithmetic verification failed for q_max")

    inv = Decimal(10) ** (-scale)
    return LotFilterGrid(
        min_qty=(Decimal(q_min_int) * inv).normalize(),
        max_qty=(Decimal(q_max_int) * inv).normalize(),
        step_size=(Decimal(common_step_int) * inv).normalize(),
    )


@exact_decimal
def floor_qty_to_grid(raw_qty: Decimal, grid: LotFilterGrid) -> Decimal:
    """Floor ``raw_qty`` onto ``grid`` using exact ``ROUND_FLOOR`` without ever rounding up.

    Returns ``ZERO`` if ``raw_qty < grid.min_qty``.
    """
    q = parse_decimal(raw_qty, name="raw_qty")
    if q < grid.min_qty:
        return ZERO
    capped = min(q, grid.max_qty)
    steps = ((capped - grid.min_qty) / grid.step_size).to_integral_value(rounding=ROUND_FLOOR)
    if steps < ZERO:
        return ZERO
    return grid.min_qty + steps * grid.step_size


@exact_decimal
def quantize_stop_adverse(stop_px: Decimal, tick_size: Decimal, *, side: int) -> Decimal:
    """Quantize stop price adversely away from entry onto ``tick_size``.

    Long (``side=+1``): floor down. Short (``side=-1``): ceil up.
    """
    p = parse_decimal(stop_px, name="stop_px")
    tick = parse_decimal(tick_size, name="tick_size")
    if p <= ZERO or tick <= ZERO or side not in (-1, 1):
        raise FilterResolutionError("Invalid price, tick_size, or side for stop quantization")
    units = p / tick
    rounding = ROUND_FLOOR if side == 1 else ROUND_CEILING
    return units.to_integral_value(rounding=rounding) * tick


# ---------------------------------------------------------------------------
# Effective-Dated Instrument Filter Specification & Schedule
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EffectiveFilterSpec:
    """Resolved exchange instrument filter carrying intersected LOT_SIZE ∩ MARKET_LOT_SIZE."""

    symbol: str
    effective_from_ms: int
    effective_to_ms: int | None
    tick_size: Decimal
    lot_step: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    funding_interval_hours: int
    term_basis: TermBasis
    filter_version: str
    source_note: str
    lot_size_grid: LotFilterGrid | None = None
    market_lot_size_grid: LotFilterGrid | None = None

    def __post_init__(self) -> None:
        if not self.symbol:
            raise FilterResolutionError("symbol must be non-empty")
        validate_utc_ms(self.effective_from_ms, name="effective_from_ms")
        if self.effective_to_ms is not None:
            validate_utc_ms(self.effective_to_ms, name="effective_to_ms")
            if self.effective_to_ms <= self.effective_from_ms:
                raise FilterResolutionError("effective_to_ms must exceed effective_from_ms")
        tick = parse_decimal(self.tick_size, name="tick_size")
        step = parse_decimal(self.lot_step, name="lot_step")
        mn = parse_decimal(self.min_qty, name="min_qty")
        mx = parse_decimal(self.max_qty, name="max_qty")
        min_not = parse_decimal(self.min_notional, name="min_notional")
        maker_bps = parse_decimal(self.maker_fee_bps, name="maker_fee_bps")
        taker_bps = parse_decimal(self.taker_fee_bps, name="taker_fee_bps")
        if tick <= ZERO or step <= ZERO or mn <= ZERO or mx < mn or min_not < ZERO:
            raise FilterResolutionError(f"Invalid positive filter parameters for {self.symbol}")
        if self.funding_interval_hours not in (1, 2, 4, 8):
            raise FilterResolutionError(
                f"Unsupported funding_interval_hours: {self.funding_interval_hours}"
            )
        object.__setattr__(self, "tick_size", tick)
        object.__setattr__(self, "lot_step", step)
        object.__setattr__(self, "min_qty", mn)
        object.__setattr__(self, "max_qty", mx)
        object.__setattr__(self, "min_notional", min_not)
        object.__setattr__(self, "maker_fee_bps", maker_bps)
        object.__setattr__(self, "taker_fee_bps", taker_bps)

    @property
    def effective_grid(self) -> LotFilterGrid:
        return LotFilterGrid(min_qty=self.min_qty, max_qty=self.max_qty, step_size=self.lot_step)

    def applies_at(self, ts_ms: int) -> bool:
        if ts_ms < self.effective_from_ms:
            return False
        return not (self.effective_to_ms is not None and ts_ms >= self.effective_to_ms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "effective_from_ms": self.effective_from_ms,
            "effective_to_ms": self.effective_to_ms,
            "tick_size": str(self.tick_size),
            "lot_step": str(self.lot_step),
            "min_qty": str(self.min_qty),
            "max_qty": str(self.max_qty),
            "min_notional": str(self.min_notional),
            "maker_fee_bps": str(self.maker_fee_bps),
            "taker_fee_bps": str(self.taker_fee_bps),
            "funding_interval_hours": self.funding_interval_hours,
            "term_basis": self.term_basis.value,
            "filter_version": self.filter_version,
            "source_note": self.source_note,
            "lot_size_grid": (
                {
                    "min_qty": str(self.lot_size_grid.min_qty),
                    "max_qty": str(self.lot_size_grid.max_qty),
                    "step_size": str(self.lot_size_grid.step_size),
                }
                if self.lot_size_grid is not None
                else None
            ),
            "market_lot_size_grid": (
                {
                    "min_qty": str(self.market_lot_size_grid.min_qty),
                    "max_qty": str(self.market_lot_size_grid.max_qty),
                    "step_size": str(self.market_lot_size_grid.step_size),
                }
                if self.market_lot_size_grid is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class FilterSchedule:
    """Non-overlapping effective-dated filter schedule for one symbol."""

    symbol: str
    entries: tuple[EffectiveFilterSpec, ...]

    def __post_init__(self) -> None:
        if not self.entries:
            raise FilterResolutionError(f"FilterSchedule for {self.symbol} requires >= 1 entry")
        ordered = tuple(sorted(self.entries, key=lambda e: e.effective_from_ms))
        for entry in ordered:
            if entry.symbol != self.symbol:
                raise FilterResolutionError(
                    f"Schedule symbol mismatch: {entry.symbol!r} != {self.symbol!r}"
                )
        for prev, curr in itertools.pairwise(ordered):
            if prev.effective_to_ms is None or prev.effective_to_ms > curr.effective_from_ms:
                raise FilterResolutionError(
                    f"Overlapping effective-dated filter entries for {self.symbol}"
                )
        object.__setattr__(self, "entries", ordered)

    def resolve(self, ts_ms: int) -> EffectiveFilterSpec | None:
        validate_utc_ms(ts_ms, name="ts_ms")
        for entry in self.entries:
            if entry.applies_at(ts_ms):
                return entry
        return None


# ---------------------------------------------------------------------------
# Pinned 25e8a76 PROXY_ASSUMPTION Terminal Filters & Effective-Dated Schedules
# ---------------------------------------------------------------------------


def _mk_filter_version(
    symbol: str,
    tag: str,
    tick: Decimal,
    lot: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
) -> str:
    return f"{symbol}:{tag}:tick={tick}:lot={lot}:minq={min_qty}:minn={min_notional}"


PINNED_PROXY_TERMINAL_FILTERS: Mapping[str, EffectiveFilterSpec] = MappingProxyType(
    {
        "BTCUSDT": EffectiveFilterSpec(
            symbol="BTCUSDT",
            effective_from_ms=DEV_START_MS,
            effective_to_ms=None,
            tick_size=Decimal("0.10"),
            lot_step=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("1000"),
            min_notional=Decimal("50"),
            maker_fee_bps=Decimal("2.0"),
            taker_fee_bps=Decimal("5.0"),
            funding_interval_hours=8,
            term_basis=TermBasis.PROXY_ASSUMPTION,
            filter_version=_mk_filter_version(
                "BTCUSDT",
                "v1_proxy_25e8a76",
                Decimal("0.10"),
                Decimal("0.001"),
                Decimal("0.001"),
                Decimal("50"),
            ),
            source_note=(
                "Pinned 25e8a76 PROXY_ASSUMPTION terminal filter (BTCUSDT 0.10/0.001/0.001/50); "
                "not a live exchange verification"
            ),
        ),
        "ETHUSDT": EffectiveFilterSpec(
            symbol="ETHUSDT",
            effective_from_ms=DEV_START_MS,
            effective_to_ms=None,
            tick_size=Decimal("0.01"),
            lot_step=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("10000"),
            min_notional=Decimal("20"),
            maker_fee_bps=Decimal("2.0"),
            taker_fee_bps=Decimal("5.0"),
            funding_interval_hours=8,
            term_basis=TermBasis.PROXY_ASSUMPTION,
            filter_version=_mk_filter_version(
                "ETHUSDT",
                "v1_proxy_25e8a76",
                Decimal("0.01"),
                Decimal("0.001"),
                Decimal("0.001"),
                Decimal("20"),
            ),
            source_note=(
                "Pinned 25e8a76 PROXY_ASSUMPTION terminal filter (ETHUSDT 0.01/0.001/0.001/20); "
                "not a live exchange verification"
            ),
        ),
        "SOLUSDT": EffectiveFilterSpec(
            symbol="SOLUSDT",
            effective_from_ms=SOL_TICK_T3_MS,
            effective_to_ms=None,
            tick_size=Decimal("0.01"),
            lot_step=Decimal("0.01"),
            min_qty=Decimal("0.01"),
            max_qty=Decimal("100000"),
            min_notional=Decimal("5"),
            maker_fee_bps=Decimal("2.0"),
            taker_fee_bps=Decimal("5.0"),
            funding_interval_hours=8,
            term_basis=TermBasis.PROXY_ASSUMPTION,
            filter_version=_mk_filter_version(
                "SOLUSDT",
                "v1_proxy_25e8a76",
                Decimal("0.01"),
                Decimal("0.01"),
                Decimal("0.01"),
                Decimal("5"),
            ),
            source_note=(
                "Pinned 25e8a76 PROXY_ASSUMPTION terminal filter (SOLUSDT 0.01/0.01/0.01/5, "
                "effective 2025-12-01 onward); never backdated prior to 2025-12-01"
            ),
        ),
    }
)

BTCUSDT_MIN_NOTIONAL_100_FIXTURE = EffectiveFilterSpec(
    symbol="BTCUSDT",
    effective_from_ms=DEV_START_MS,
    effective_to_ms=None,
    tick_size=Decimal("0.10"),
    lot_step=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    max_qty=Decimal("1000"),
    min_notional=Decimal("100"),
    maker_fee_bps=Decimal("2.0"),
    taker_fee_bps=Decimal("5.0"),
    funding_interval_hours=8,
    term_basis=TermBasis.SENSITIVITY_FIXTURE,
    filter_version=_mk_filter_version(
        "BTCUSDT",
        "v1_sens_minn100",
        Decimal("0.10"),
        Decimal("0.001"),
        Decimal("0.001"),
        Decimal("100"),
    ),
    source_note=(
        "Explicit BTCUSDT_MIN_NOTIONAL_100 sensitivity fixture (minNotional=100 USDT); "
        "sensitivity scenario only, not a verified live exchange filter"
    ),
)

HISTORICAL_FILTER_SCHEDULES: Mapping[str, FilterSchedule] = MappingProxyType(
    {
        "BTCUSDT": FilterSchedule("BTCUSDT", (PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"],)),
        "ETHUSDT": FilterSchedule("ETHUSDT", (PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],)),
        "SOLUSDT": FilterSchedule(
            "SOLUSDT",
            (
                EffectiveFilterSpec(
                    symbol="SOLUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=SOL_TICK_T1_MS,
                    tick_size=Decimal("0.001"),
                    lot_step=Decimal("0.01"),
                    min_qty=Decimal("0.01"),
                    max_qty=Decimal("100000"),
                    min_notional=Decimal("5"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis=TermBasis.PROXY_ASSUMPTION,
                    filter_version=_mk_filter_version(
                        "SOLUSDT",
                        "v1_hist_2021_12",
                        Decimal("0.001"),
                        Decimal("0.01"),
                        Decimal("0.01"),
                        Decimal("5"),
                    ),
                    source_note="Effective-dated SOLUSDT 0.001 tick (2021-12..2022-01)",
                ),
                EffectiveFilterSpec(
                    symbol="SOLUSDT",
                    effective_from_ms=SOL_TICK_T1_MS,
                    effective_to_ms=SOL_TICK_T2_MS,
                    tick_size=Decimal("0.01"),
                    lot_step=Decimal("0.01"),
                    min_qty=Decimal("0.01"),
                    max_qty=Decimal("100000"),
                    min_notional=Decimal("5"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis=TermBasis.PROXY_ASSUMPTION,
                    filter_version=_mk_filter_version(
                        "SOLUSDT",
                        "v1_hist_2022_02",
                        Decimal("0.01"),
                        Decimal("0.01"),
                        Decimal("0.01"),
                        Decimal("5"),
                    ),
                    source_note="Effective-dated SOLUSDT 0.01 tick (2022-02..2022-10)",
                ),
                EffectiveFilterSpec(
                    symbol="SOLUSDT",
                    effective_from_ms=SOL_TICK_T2_MS,
                    effective_to_ms=SOL_TICK_T3_MS,
                    tick_size=Decimal("0.001"),
                    lot_step=Decimal("0.01"),
                    min_qty=Decimal("0.01"),
                    max_qty=Decimal("100000"),
                    min_notional=Decimal("5"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis=TermBasis.PROXY_ASSUMPTION,
                    filter_version=_mk_filter_version(
                        "SOLUSDT",
                        "v1_hist_2022_11",
                        Decimal("0.001"),
                        Decimal("0.01"),
                        Decimal("0.01"),
                        Decimal("5"),
                    ),
                    source_note=(
                        "Effective-dated SOLUSDT 0.001 tick (2022-11..2025-11); "
                        "prevents leaking 2025-12 0.01 tick backward"
                    ),
                ),
                PINNED_PROXY_TERMINAL_FILTERS["SOLUSDT"],
            ),
        ),
    }
)


def resolve_effective_filter(
    symbol: str,
    ts_ms: int,
    *,
    schedules: Mapping[str, FilterSchedule] = HISTORICAL_FILTER_SCHEDULES,
) -> EffectiveFilterSpec | None:
    """Resolve effective-dated filter for ``(symbol, ts_ms)``; returns ``None`` if unavailable."""
    schedule = schedules.get(symbol)
    if schedule is None:
        return None
    return schedule.resolve(ts_ms)


# ---------------------------------------------------------------------------
# Offline /fapi/v1/exchangeInfo Fixture Parser (Zero Network Calls)
# ---------------------------------------------------------------------------


def parse_exchange_info_fixture(
    payload: Mapping[str, Any],
    *,
    snapshot_ms: int,
    symbols_filter: frozenset[str] | None = None,
    term_basis: TermBasis = TermBasis.VERIFIED_EXCHANGE_SPEC,
    maker_fee_bps: Decimal = Decimal("2.0"),
    taker_fee_bps: Decimal = Decimal("5.0"),
    funding_interval_hours: int = 8,
    source_note: str = "offline /fapi/v1/exchangeInfo fixture",
) -> dict[str, EffectiveFilterSpec]:
    """Parse an offline ``/fapi/v1/exchangeInfo`` JSON fixture into intersected filter specs.

    Enforces exact ``LOT_SIZE ∩ MARKET_LOT_SIZE`` intersection and fails closed with
    ``FilterResolutionError`` if any required filter is missing, malformed, or incompatible.
    """
    validate_utc_ms(snapshot_ms, name="snapshot_ms")
    if not isinstance(payload, Mapping) or "symbols" not in payload:
        raise FilterResolutionError("exchangeInfo fixture missing top-level 'symbols' list")
    raw_symbols = payload["symbols"]
    if not isinstance(raw_symbols, (list, tuple)) or not raw_symbols:
        raise FilterResolutionError("exchangeInfo fixture 'symbols' must be a non-empty list")

    resolved: dict[str, EffectiveFilterSpec] = {}
    for entry in raw_symbols:
        if not isinstance(entry, Mapping):
            raise FilterResolutionError("Malformed symbol entry in exchangeInfo fixture")
        sym = entry.get("symbol")
        if not isinstance(sym, str) or not sym:
            raise FilterResolutionError("Symbol entry missing valid 'symbol' string")
        if symbols_filter is not None and sym not in symbols_filter:
            continue
        raw_filters = entry.get("filters")
        if not isinstance(raw_filters, (list, tuple)):
            raise FilterResolutionError(f"Symbol {sym} missing 'filters' list")

        by_type: dict[str, Mapping[str, Any]] = {}
        for flt in raw_filters:
            if isinstance(flt, Mapping) and isinstance(flt.get("filterType"), str):
                by_type[flt["filterType"]] = flt

        for req_type in ("PRICE_FILTER", "LOT_SIZE", "MARKET_LOT_SIZE", "MIN_NOTIONAL"):
            if req_type not in by_type:
                raise FilterResolutionError(
                    f"Symbol {sym} missing required filter {req_type!r} (fail-closed)"
                )

        price_f = by_type["PRICE_FILTER"]
        lot_f = by_type["LOT_SIZE"]
        mkt_f = by_type["MARKET_LOT_SIZE"]
        min_not_f = by_type["MIN_NOTIONAL"]

        try:
            tick_size = parse_decimal(price_f["tickSize"], name="PRICE_FILTER.tickSize")
            lot_grid = LotFilterGrid(
                min_qty=parse_decimal(lot_f["minQty"], name="LOT_SIZE.minQty"),
                max_qty=parse_decimal(lot_f["maxQty"], name="LOT_SIZE.maxQty"),
                step_size=parse_decimal(lot_f["stepSize"], name="LOT_SIZE.stepSize"),
            )
            market_grid = LotFilterGrid(
                min_qty=parse_decimal(mkt_f["minQty"], name="MARKET_LOT_SIZE.minQty"),
                max_qty=parse_decimal(mkt_f["maxQty"], name="MARKET_LOT_SIZE.maxQty"),
                step_size=parse_decimal(mkt_f["stepSize"], name="MARKET_LOT_SIZE.stepSize"),
            )
            raw_min_not = min_not_f.get("notional", min_not_f.get("minNotional"))
            if raw_min_not is None:
                raise FilterResolutionError(f"Symbol {sym} MIN_NOTIONAL missing 'notional'")
            min_notional = parse_decimal(raw_min_not, name="MIN_NOTIONAL.notional")
        except KeyError as exc:
            raise FilterResolutionError(f"Symbol {sym} filter missing field {exc}") from exc
        except Exception as exc:
            if isinstance(exc, FilterResolutionError):
                raise
            raise FilterResolutionError(f"Symbol {sym} malformed filter: {exc}") from exc

        if tick_size <= ZERO or min_notional < ZERO:
            raise FilterResolutionError(
                f"Symbol {sym} invalid tick_size={tick_size} or min_notional={min_notional}"
            )

        intersected = intersect_lot_grids(lot_grid, market_grid)
        version = _mk_filter_version(
            sym,
            f"exchangeInfo@{snapshot_ms}",
            tick_size,
            intersected.step_size,
            intersected.min_qty,
            min_notional,
        )
        resolved[sym] = EffectiveFilterSpec(
            symbol=sym,
            effective_from_ms=snapshot_ms,
            effective_to_ms=None,
            tick_size=tick_size,
            lot_step=intersected.step_size,
            min_qty=intersected.min_qty,
            max_qty=intersected.max_qty,
            min_notional=min_notional,
            maker_fee_bps=maker_fee_bps,
            taker_fee_bps=taker_fee_bps,
            funding_interval_hours=funding_interval_hours,
            term_basis=term_basis,
            filter_version=version,
            source_note=source_note,
            lot_size_grid=lot_grid,
            market_lot_size_grid=market_grid,
        )

    if symbols_filter is not None:
        missing = sorted(symbols_filter - set(resolved))
        if missing:
            raise FilterResolutionError(
                f"exchangeInfo fixture missing requested symbols: {missing}"
            )
    return resolved


# ---------------------------------------------------------------------------
# Exact Decimal ROUND_FLOOR Sizing & Ordered Fail-Closed Admission (Spec 3.5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SizingConstraints:
    """Account/portfolio sizing limits evaluated in exact Spec 3.5 order."""

    sleeve: str = "A"
    held_sleeve_a_risk_usdt: Decimal = ZERO
    pending_sleeve_a_risk_usdt: Decimal = ZERO
    held_gross_risk_usdt: Decimal = ZERO
    pending_gross_risk_usdt: Decimal = ZERO
    sleeve_a_gross_cap_fraction: Decimal = DEFAULT_SLEEVE_A_GROSS_CAP
    combined_ab_gross_cap_fraction: Decimal = DEFAULT_COMBINED_AB_GROSS_CAP
    held_notional_usdt: Decimal = ZERO
    pending_notional_usdt: Decimal = ZERO
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE
    held_margin_used_usdt: Decimal = ZERO
    pending_margin_reserved_usdt: Decimal = ZERO
    initial_margin_rate: Decimal = DEFAULT_INITIAL_MARGIN_RATE
    entry_impact_bps: Decimal = ZERO
    entry_fee_bps: Decimal = Decimal("5.0")
    max_lot_distortion: Decimal = DEFAULT_MAX_LOT_DISTORTION
    quantize_stop: bool = True


@dataclass(frozen=True, slots=True)
class SizingEvaluation:
    """Exact Decimal sizing outcome with ordered fail-closed reject code and distortion."""

    symbol: str
    side: int
    admission_status: AdmissionStatus
    reject_code: RejectCode | None
    filter_version: str
    term_basis: TermBasis
    pre_nav: Decimal
    reference_px: Decimal
    mark_px: Decimal | None
    stop_px: Decimal | None
    unit_risk: Decimal
    requested_risk_usdt: Decimal
    granted_risk_usdt: Decimal
    raw_qty: Decimal
    rounded_qty: Decimal
    expected_notional: Decimal
    actual_risk_usdt: Decimal
    projected_gross_leverage: Decimal
    margin_required_usdt: Decimal
    lot_distortion: Decimal | None
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "admission_status": self.admission_status.value,
            "reject_code": self.reject_code.value if self.reject_code is not None else None,
            "filter_version": self.filter_version,
            "term_basis": self.term_basis.value,
            "pre_nav": str(self.pre_nav),
            "reference_px": str(self.reference_px),
            "mark_px": str(self.mark_px) if self.mark_px is not None else None,
            "stop_px": str(self.stop_px) if self.stop_px is not None else None,
            "unit_risk": str(self.unit_risk),
            "requested_risk_usdt": str(self.requested_risk_usdt),
            "granted_risk_usdt": str(self.granted_risk_usdt),
            "raw_qty": str(self.raw_qty),
            "rounded_qty": str(self.rounded_qty),
            "expected_notional": str(self.expected_notional),
            "actual_risk_usdt": str(self.actual_risk_usdt),
            "projected_gross_leverage": str(self.projected_gross_leverage),
            "margin_required_usdt": str(self.margin_required_usdt),
            "lot_distortion": (
                str(self.lot_distortion) if self.lot_distortion is not None else None
            ),
            "detail": self.detail,
        }


@exact_decimal
def evaluate_order_sizing(
    *,
    symbol: str,
    side: int,
    nav: Decimal,
    reference_px: Decimal,
    stop_px: Decimal | None,
    requested_risk_usdt: Decimal,
    granted_risk_usdt: Decimal | None = None,
    mark_px: Decimal | None = None,
    filter_spec: EffectiveFilterSpec | None = None,
    constraints: SizingConstraints | None = None,
    target_qty: Decimal | None = None,
    order_px: Decimal | None = None,
) -> SizingEvaluation:
    """Evaluate exact Decimal ``ROUND_FLOOR`` order sizing in strict Spec 3.5 reject order.

    Reject order:
      1. ``FILTER_UNAVAILABLE``
      2. ``INVALID_STOP``
      3. ``BELOW_MIN_QTY``
      4. ``BELOW_MIN_NOTIONAL``
      5. ``RISK_BREACH``
      6. ``LEVERAGE_BREACH``
      7. ``MARGIN_REJECT``
      8. ``LOT_DISTORTION_REJECT`` (strict ``Distortion > 0.25``; ``== 0.25`` PASSES)

    Enforces P1-01 risk grant & quantity bounds:
      - Rejects ``granted_risk_usdt > requested_risk_usdt`` and non-positive budgets fail-closed.
      - Caps executed quantity by the tightest of original intent ``target_qty``,
        ``requested_risk_usdt``, ``granted_risk_usdt``, and remaining risk/leverage/margin capacity.
      - Never rounds up to the minimum legal ticket and never lets precision adjustment breach risk.
    """
    cfg = constraints or SizingConstraints()
    nav_d = parse_decimal(nav, name="nav")
    ref_d = parse_decimal(reference_px, name="reference_px")
    req_risk = parse_decimal(requested_risk_usdt, name="requested_risk_usdt")
    grant_risk = (
        req_risk
        if granted_risk_usdt is None
        else parse_decimal(granted_risk_usdt, name="granted_risk_usdt")
    )
    mark_d = None if mark_px is None else parse_decimal(mark_px, name="mark_px")
    target_qty_d = None if target_qty is None else parse_decimal(target_qty, name="target_qty")
    order_px_d = None if order_px is None else parse_decimal(order_px, name="order_px")

    def _reject(
        code: RejectCode,
        detail: str,
        *,
        q_stop: Decimal | None = stop_px,
        unit: Decimal = ZERO,
        raw_q: Decimal = ZERO,
        rnd_q: Decimal = ZERO,
        exp_not: Decimal = ZERO,
        act_risk: Decimal = ZERO,
        proj_lev: Decimal = ZERO,
        margin_req: Decimal = ZERO,
        dist: Decimal | None = None,
    ) -> SizingEvaluation:
        return SizingEvaluation(
            symbol=symbol,
            side=side,
            admission_status=AdmissionStatus.REJECTED,
            reject_code=code,
            filter_version=(
                filter_spec.filter_version if filter_spec is not None else "UNAVAILABLE"
            ),
            term_basis=(
                filter_spec.term_basis if filter_spec is not None else TermBasis.PROXY_ASSUMPTION
            ),
            pre_nav=nav_d,
            reference_px=ref_d,
            mark_px=mark_d,
            stop_px=q_stop,
            unit_risk=unit,
            requested_risk_usdt=req_risk,
            granted_risk_usdt=grant_risk,
            raw_qty=raw_q,
            rounded_qty=rnd_q,
            expected_notional=exp_not,
            actual_risk_usdt=act_risk,
            projected_gross_leverage=proj_lev,
            margin_required_usdt=margin_req,
            lot_distortion=dist,
            detail=detail,
        )

    # 1. FILTER_UNAVAILABLE
    if filter_spec is None or filter_spec.symbol != symbol:
        return _reject(RejectCode.FILTER_UNAVAILABLE, f"Filter unavailable for symbol {symbol!r}")
    if (
        side not in (-1, 1)
        or nav_d <= ZERO
        or ref_d <= ZERO
        or (mark_d is not None and mark_d <= ZERO)
    ):
        return _reject(
            RejectCode.FILTER_UNAVAILABLE,
            "Invalid side, non-positive NAV, or non-positive reference/mark price",
        )
    try:
        grid = filter_spec.effective_grid
    except FilterResolutionError as exc:
        return _reject(RejectCode.FILTER_UNAVAILABLE, str(exc))

    # 2. INVALID_STOP
    if stop_px is None:
        return _reject(RejectCode.INVALID_STOP, "stop_px is required for entry sizing")
    stop_d = parse_decimal(stop_px, name="stop_px")
    if stop_d <= ZERO:
        return _reject(RejectCode.INVALID_STOP, f"Non-positive stop_px={stop_d}", q_stop=stop_d)
    if cfg.quantize_stop:
        try:
            q_stop = quantize_stop_adverse(stop_d, filter_spec.tick_size, side=side)
        except FilterResolutionError as exc:
            return _reject(RejectCode.INVALID_STOP, str(exc), q_stop=stop_d)
    else:
        q_stop = stop_d
    if q_stop <= ZERO:
        return _reject(RejectCode.INVALID_STOP, f"Quantized stop_px <= 0: {q_stop}", q_stop=q_stop)

    impact_rate = cfg.entry_impact_bps / BPS_SCALE
    entry_px = ref_d * (ONE + Decimal(side) * impact_rate)
    effective_mark = mark_d if mark_d is not None else ref_d
    if (
        (ref_d - q_stop) * side <= ZERO
        or (entry_px - q_stop) * side <= ZERO
        or (effective_mark - q_stop) * side <= ZERO
    ):
        return _reject(
            RejectCode.INVALID_STOP,
            f"Stop {q_stop} is on wrong side of reference={ref_d} / mark={effective_mark} "
            f"for side={side}",
            q_stop=q_stop,
        )

    risk_entry_px = entry_px
    if order_px_d is not None:
        if order_px_d <= ZERO or (order_px_d - q_stop) * side <= ZERO:
            return _reject(
                RejectCode.INVALID_STOP,
                f"Invalid order_px={order_px_d} relative to stop {q_stop} for side={side}",
                q_stop=q_stop,
            )
        risk_entry_px = max(entry_px, order_px_d) if side == 1 else min(entry_px, order_px_d)

    unit_risk = abs(risk_entry_px - q_stop)
    if unit_risk <= ZERO:
        return _reject(RejectCode.INVALID_STOP, "Unit risk is non-positive", q_stop=q_stop)

    # P1-01: Reject illegal/non-positive risk grants fail-closed before sizing
    if req_risk <= ZERO:
        return _reject(
            RejectCode.RISK_BREACH,
            f"Non-positive requested risk budget B_requested={req_risk}",
            q_stop=q_stop,
            unit=unit_risk,
        )
    if grant_risk <= ZERO:
        return _reject(
            RejectCode.RISK_BREACH,
            f"Non-positive granted risk budget B_granted={grant_risk}",
            q_stop=q_stop,
            unit=unit_risk,
        )
    if grant_risk > req_risk:
        return _reject(
            RejectCode.RISK_BREACH,
            f"Illegal risk grant: granted_risk_usdt={grant_risk} > requested_risk_usdt={req_risk}",
            q_stop=q_stop,
            unit=unit_risk,
        )

    # 3. BELOW_MIN_QTY (exact ROUND_FLOOR onto intersected offset grid; NEVER round up)
    if target_qty_d is not None and target_qty_d <= ZERO:
        return _reject(
            RejectCode.BELOW_MIN_QTY,
            f"Non-positive original intent target_qty={target_qty_d}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=ZERO,
            rnd_q=ZERO,
        )

    authorized_risk = min(req_risk, grant_risk)
    if target_qty_d is not None and target_qty_d * unit_risk < authorized_risk:
        raw_qty = target_qty_d
        effective_risk_budget = target_qty_d * unit_risk
    else:
        raw_qty = authorized_risk / unit_risk
        effective_risk_budget = authorized_risk

    rounded_qty = floor_qty_to_grid(raw_qty, grid)
    if rounded_qty < grid.min_qty or rounded_qty <= ZERO:
        return _reject(
            RejectCode.BELOW_MIN_QTY,
            f"raw_qty={raw_qty:.8f} floors below min_qty={grid.min_qty} "
            f"(step={grid.step_size}); rounding up is forbidden",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=ZERO,
        )
    if (
        rounded_qty > raw_qty
        or (target_qty_d is not None and rounded_qty > target_qty_d)
        or not grid.contains(rounded_qty)
    ):
        return _reject(
            RejectCode.RISK_BREACH,
            f"Precision-adjusted qty={rounded_qty} breaches upper bound raw_qty={raw_qty} "
            f"or grid={grid}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
        )

    # 4. BELOW_MIN_NOTIONAL
    expected_notional = rounded_qty * ref_d
    if expected_notional < filter_spec.min_notional:
        return _reject(
            RejectCode.BELOW_MIN_NOTIONAL,
            f"expected_notional={expected_notional} < min_notional={filter_spec.min_notional}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
        )

    # 5. RISK_BREACH (actual_risk must stay <= granted, requested, effective & remaining caps)
    actual_risk = rounded_qty * unit_risk
    projected_combined_risk = cfg.held_gross_risk_usdt + cfg.pending_gross_risk_usdt + actual_risk
    combined_cap_usdt = nav_d * cfg.combined_ab_gross_cap_fraction
    projected_a_risk = cfg.held_sleeve_a_risk_usdt + cfg.pending_sleeve_a_risk_usdt + actual_risk
    sleeve_a_cap_usdt = nav_d * cfg.sleeve_a_gross_cap_fraction
    if actual_risk > grant_risk or actual_risk > req_risk or actual_risk > effective_risk_budget:
        return _reject(
            RejectCode.RISK_BREACH,
            f"actual_risk={actual_risk} exceeds authorized budget "
            f"(granted={grant_risk}, requested={req_risk}, effective={effective_risk_budget})",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
        )
    if cfg.sleeve == "A" and projected_a_risk > sleeve_a_cap_usdt:
        return _reject(
            RejectCode.RISK_BREACH,
            f"Projected Sleeve A risk {projected_a_risk} > cap {sleeve_a_cap_usdt}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
        )
    if projected_combined_risk > combined_cap_usdt:
        return _reject(
            RejectCode.RISK_BREACH,
            f"Projected combined A+B risk {projected_combined_risk} > cap {combined_cap_usdt}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
        )

    # 6. LEVERAGE_BREACH (planned held + pending + new gross leverage > 5x)
    order_mark_notional = rounded_qty * effective_mark
    projected_gross_leverage = (
        cfg.held_notional_usdt + cfg.pending_notional_usdt + order_mark_notional
    ) / nav_d
    if projected_gross_leverage > cfg.max_gross_leverage:
        return _reject(
            RejectCode.LEVERAGE_BREACH,
            f"Projected gross leverage {projected_gross_leverage:.6f}x > "
            f"cap {cfg.max_gross_leverage}x",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
            proj_lev=projected_gross_leverage,
        )

    # 7. MARGIN_REJECT
    fee_rate = cfg.entry_fee_bps / BPS_SCALE
    margin_required = (
        order_mark_notional * cfg.initial_margin_rate
        + rounded_qty * abs(risk_entry_px - effective_mark)
        + order_mark_notional * fee_rate
    )
    available_margin = nav_d - cfg.held_margin_used_usdt - cfg.pending_margin_reserved_usdt
    if available_margin <= ZERO or margin_required > available_margin:
        return _reject(
            RejectCode.MARGIN_REJECT,
            f"margin_required={margin_required} > available_margin={available_margin}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
            proj_lev=projected_gross_leverage,
            margin_req=margin_required,
        )

    # 8. LOT_DISTORTION_REJECT: Distortion = 1 - (q_order * U) / B_effective > 0.25
    # Exact 0.25 PASSES; 0.2501 REJECTS. Original B_granted denominator is NEVER shrunk
    # unless strictly capped by an explicit tighter original intent target_qty.
    lot_distortion = ONE - actual_risk / effective_risk_budget
    if lot_distortion > cfg.max_lot_distortion:
        return _reject(
            RejectCode.LOT_DISTORTION_REJECT,
            f"lot_distortion={lot_distortion:.6f} > max={cfg.max_lot_distortion}",
            q_stop=q_stop,
            unit=unit_risk,
            raw_q=raw_qty,
            rnd_q=rounded_qty,
            exp_not=expected_notional,
            act_risk=actual_risk,
            proj_lev=projected_gross_leverage,
            margin_req=margin_required,
            dist=lot_distortion,
        )

    return SizingEvaluation(
        symbol=symbol,
        side=side,
        admission_status=AdmissionStatus.ADMITTED,
        reject_code=None,
        filter_version=filter_spec.filter_version,
        term_basis=filter_spec.term_basis,
        pre_nav=nav_d,
        reference_px=ref_d,
        mark_px=effective_mark,
        stop_px=q_stop,
        unit_risk=unit_risk,
        requested_risk_usdt=req_risk,
        granted_risk_usdt=grant_risk,
        raw_qty=raw_qty,
        rounded_qty=rounded_qty,
        expected_notional=expected_notional,
        actual_risk_usdt=actual_risk,
        projected_gross_leverage=projected_gross_leverage,
        margin_required_usdt=margin_required,
        lot_distortion=lot_distortion,
        detail="ADMITTED",
    )


# ---------------------------------------------------------------------------
# Small-Account Feasibility & Filter Boundary Matrix (Spec 3.5)
# ---------------------------------------------------------------------------


def build_offline_exchange_info_fixtures() -> dict[str, dict[str, Any]]:
    """Build deterministic offline ``/fapi/v1/exchangeInfo`` fixtures for unit & artifact checks."""
    return {
        "standard_core3_proxy": {
            "timezone": "UTC",
            "serverTime": 1_767_225_600_000,
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "1000",
                            "stepSize": "0.001",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "120",
                            "stepSize": "0.001",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "50"},
                    ],
                },
                {
                    "symbol": "ETHUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "10000",
                            "stepSize": "0.001",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "2000",
                            "stepSize": "0.001",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "20"},
                    ],
                },
                {
                    "symbol": "SOLUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.01",
                            "maxQty": "100000",
                            "stepSize": "0.01",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.01",
                            "maxQty": "10000",
                            "stepSize": "0.01",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ],
                },
            ],
        },
        "dual_filter_different_steps": {
            "timezone": "UTC",
            "serverTime": 1_767_225_600_000,
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.002",
                            "maxQty": "100",
                            "stepSize": "0.002",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.003",
                            "maxQty": "50",
                            "stepSize": "0.003",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "50"},
                    ],
                }
            ],
        },
        "dual_filter_offset_grid_compatible": {
            "timezone": "UTC",
            "serverTime": 1_767_225_600_000,
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.003",
                            "maxQty": "1.003",
                            "stepSize": "0.004",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "0.505",
                            "stepSize": "0.006",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "50"},
                    ],
                }
            ],
        },
        "dual_filter_offset_grid_incompatible": {
            "timezone": "UTC",
            "serverTime": 1_767_225_600_000,
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.001",
                            "maxQty": "10",
                            "stepSize": "0.002",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0.002",
                            "maxQty": "10",
                            "stepSize": "0.002",
                        },
                        {"filterType": "MIN_NOTIONAL", "notional": "50"},
                    ],
                }
            ],
        },
    }


def run_small_account_feasibility_matrix() -> dict[str, Any]:
    """Run complete Spec 3.5 small-account feasibility & boundary verification matrix."""
    btc_50 = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    btc_100 = BTCUSDT_MIN_NOTIONAL_100_FIXTURE
    eth_flt = PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"]
    sol_flt = PINNED_PROXY_TERMINAL_FILTERS["SOLUSDT"]

    # Reference price & stop profiles (BTC pinned explicitly to $95k/<100k & $105k/>=100k @ 2.73% stop;
    # ETH & SOL set to representative 2025-2026 DEV Sleeve A 1.5*ATR_4H medians)
    market_profiles: tuple[dict[str, Any], ...] = (
        {
            "profile_id": "BTC_95K_MINN50",
            "symbol": "BTCUSDT",
            "reference_px": Decimal("95000"),
            "stop_pct": Decimal("0.0273"),
            "filter": btc_50,
            "btc_regime": "<100k",
            "min_notional": Decimal("50"),
        },
        {
            "profile_id": "BTC_95K_MINN100",
            "symbol": "BTCUSDT",
            "reference_px": Decimal("95000"),
            "stop_pct": Decimal("0.0273"),
            "filter": btc_100,
            "btc_regime": "<100k",
            "min_notional": Decimal("100"),
        },
        {
            "profile_id": "BTC_105K_MINN50",
            "symbol": "BTCUSDT",
            "reference_px": Decimal("105000"),
            "stop_pct": Decimal("0.0273"),
            "filter": btc_50,
            "btc_regime": ">=100k",
            "min_notional": Decimal("50"),
        },
        {
            "profile_id": "BTC_105K_MINN100",
            "symbol": "BTCUSDT",
            "reference_px": Decimal("105000"),
            "stop_pct": Decimal("0.0273"),
            "filter": btc_100,
            "btc_regime": ">=100k",
            "min_notional": Decimal("100"),
        },
        {
            "profile_id": "ETH_2800_MINN20",
            "symbol": "ETHUSDT",
            "reference_px": Decimal("2800"),
            "stop_pct": Decimal("0.0288"),
            "filter": eth_flt,
            "btc_regime": "N/A",
            "min_notional": Decimal("20"),
        },
        {
            "profile_id": "SOL_150_MINN5",
            "symbol": "SOLUSDT",
            "reference_px": Decimal("150"),
            "stop_pct": Decimal("0.0336"),
            "filter": sol_flt,
            "btc_regime": "N/A",
            "min_notional": Decimal("5"),
        },
    )

    # Required account tiers from Spec 3.5
    account_tiers: tuple[dict[str, Any], ...] = (
        {
            "tier_id": "USD70_ETH_SOL_LAB_250",
            "label": "70 USDT (ETH+SOL lab @ 2.50%)",
            "nav": Decimal("70"),
            "policy": "AGG_250_LAB",
            "effective_risk_fraction": Decimal("0.025"),
        },
        {
            "tier_id": "USD70_ETH_SOL_LAB_175",
            "label": "70 USDT (ETH+SOL lab @ 1.75%)",
            "nav": Decimal("70"),
            "policy": "MOD_175_LAB",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD200_3ASSET_250",
            "label": "200 USDT (2.50% 3-asset lab)",
            "nav": Decimal("200"),
            "policy": "AGG_250_LAB",
            "effective_risk_fraction": Decimal("0.025"),
        },
        {
            "tier_id": "USD200_3ASSET_175",
            "label": "200 USDT (1.75% 3-asset lab)",
            "nav": Decimal("200"),
            "policy": "MOD_175_LAB",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD500_MOD175",
            "label": "500 USDT (MOD_175 @ 1.75%)",
            "nav": Decimal("500"),
            "policy": "MOD_175",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD800_MOD175",
            "label": "800 USDT (MOD_175 @ 1.75%)",
            "nav": Decimal("800"),
            "policy": "MOD_175",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD800_MOD175_BATCH_ISO",
            "label": "800 USDT (MOD_175 x Batch isolated @ 0.875%)",
            "nav": Decimal("800"),
            "policy": "MOD_175_BATCH_ISO",
            "effective_risk_fraction": Decimal("0.00875"),
        },
        {
            "tier_id": "USD1000_MOD175_BATCH_SYNC",
            "label": "1,000 USDT (MOD_175 x Batch sync @ 1.75%)",
            "nav": Decimal("1000"),
            "policy": "MOD_175_BATCH_SYNC",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD1000_MOD175_BATCH_ISO",
            "label": "1,000 USDT (MOD_175 x Batch isolated @ 0.875%)",
            "nav": Decimal("1000"),
            "policy": "MOD_175_BATCH_ISO",
            "effective_risk_fraction": Decimal("0.00875"),
        },
        {
            "tier_id": "USD1000_MOD175_BATCH_DD",
            "label": "1,000 USDT (MOD_175 x Batch x DD-Throttle @ 0.4375%)",
            "nav": Decimal("1000"),
            "policy": "MOD_175_BATCH_DD",
            "effective_risk_fraction": Decimal("0.004375"),
        },
        {
            "tier_id": "USD2000_MOD175_BATCH_SYNC",
            "label": "2,000 USDT (MOD_175 x Batch sync @ 1.75%)",
            "nav": Decimal("2000"),
            "policy": "MOD_175_BATCH_SYNC",
            "effective_risk_fraction": Decimal("0.0175"),
        },
        {
            "tier_id": "USD2000_MOD175_BATCH_ISO",
            "label": "2,000 USDT (MOD_175 x Batch isolated @ 0.875%)",
            "nav": Decimal("2000"),
            "policy": "MOD_175_BATCH_ISO",
            "effective_risk_fraction": Decimal("0.00875"),
        },
        {
            "tier_id": "USD2000_MOD175_BATCH_DD",
            "label": "2,000 USDT (MOD_175 x Batch x DD-Throttle @ 0.4375%)",
            "nav": Decimal("2000"),
            "policy": "MOD_175_BATCH_DD",
            "effective_risk_fraction": Decimal("0.004375"),
        },
    )

    rows: list[dict[str, Any]] = []
    for tier in account_tiers:
        for prof in market_profiles:
            ref_px: Decimal = prof["reference_px"]
            stop_px = ref_px * (ONE - prof["stop_pct"])
            budget = tier["nav"] * tier["effective_risk_fraction"]
            res = evaluate_order_sizing(
                symbol=prof["symbol"],
                side=1,
                nav=tier["nav"],
                reference_px=ref_px,
                mark_px=ref_px,
                stop_px=stop_px,
                requested_risk_usdt=budget,
                granted_risk_usdt=budget,
                filter_spec=prof["filter"],
            )
            rows.append(
                {
                    "tier_id": tier["tier_id"],
                    "tier_label": tier["label"],
                    "nav_usdt": str(tier["nav"]),
                    "policy": tier["policy"],
                    "effective_risk_fraction": str(tier["effective_risk_fraction"]),
                    "profile_id": prof["profile_id"],
                    "symbol": prof["symbol"],
                    "btc_regime": prof["btc_regime"],
                    "min_notional": str(prof["min_notional"]),
                    "reference_px": str(ref_px),
                    "stop_pct": str(prof["stop_pct"]),
                    "evaluation": res.as_dict(),
                }
            )

    # Explicit boundary checks mandated by Spec 3.5
    fixtures = build_offline_exchange_info_fixtures()
    dual_diff_steps = parse_exchange_info_fixture(
        fixtures["dual_filter_different_steps"], snapshot_ms=1_767_225_600_000
    )["BTCUSDT"]
    dual_offset_ok = parse_exchange_info_fixture(
        fixtures["dual_filter_offset_grid_compatible"], snapshot_ms=1_767_225_600_000
    )["BTCUSDT"]
    incompatible_rejected = False
    incompatible_error = ""
    try:
        parse_exchange_info_fixture(
            fixtures["dual_filter_offset_grid_incompatible"], snapshot_ms=1_767_225_600_000
        )
    except FilterResolutionError as exc:
        incompatible_rejected = True
        incompatible_error = str(exc)

    # Exact min_qty PASS vs min_qty - 1 lot (below min_qty) REJECT
    exact_min_qty_eval = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("95000"),
        mark_px=Decimal("95000"),
        stop_px=Decimal("92500"),  # U = 2500
        requested_risk_usdt=Decimal("2.5"),
        granted_risk_usdt=Decimal("2.5"),  # raw_qty = 0.001 == exact min_qty
        filter_spec=btc_50,
    )
    below_min_qty_eval = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("95000"),
        mark_px=Decimal("95000"),
        stop_px=Decimal("92500"),  # U = 2500
        requested_risk_usdt=Decimal("2.499"),
        granted_risk_usdt=Decimal("2.499"),  # raw_qty = 0.0009996 < min_qty (0.001)
        filter_spec=btc_50,
    )

    # Exact 25.00% distortion equality (PASS) vs 25.01% (LOT_DISTORTION_REJECT)
    # Using BTC min_notional=50 at ref=60000:
    # q_order = 0.001 (notional = 60 >= 50).
    # For exact 25.00%: U = 3000, B_granted = 4.0 -> 1 - 3.0/4.0 = 0.25 -> PASS!
    # For exact 25.01%: U = 2999.6, B_granted = 4.0 -> 1 - 2.9996/4.0 = 0.2501 -> LOT_DISTORTION_REJECT!
    dist_exact_25_pass = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("60000"),
        mark_px=Decimal("60000"),
        stop_px=Decimal("57000"),
        requested_risk_usdt=Decimal("4"),
        granted_risk_usdt=Decimal("4"),
        filter_spec=btc_50,
    )
    dist_2501_reject = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("60000"),
        mark_px=Decimal("60000"),
        stop_px=Decimal("57000.4"),
        requested_risk_usdt=Decimal("4"),
        granted_risk_usdt=Decimal("4"),
        filter_spec=btc_50,
    )

    # Historical effective-dated SOLUSDT no-backward-leak verification
    sol_2025_11 = resolve_effective_filter("SOLUSDT", SOL_TICK_T3_MS - 1)
    sol_2025_12 = resolve_effective_filter("SOLUSDT", SOL_TICK_T3_MS)

    boundary_checks = {
        "dual_filter_different_steps": {
            "lot_size": "min=0.002,max=100,step=0.002",
            "market_lot_size": "min=0.003,max=50,step=0.003",
            "intersected_min_qty": str(dual_diff_steps.min_qty),
            "intersected_max_qty": str(dual_diff_steps.max_qty),
            "intersected_step_size": str(dual_diff_steps.lot_step),
            "passed": (
                dual_diff_steps.min_qty == Decimal("0.006")
                and dual_diff_steps.lot_step == Decimal("0.006")
                and dual_diff_steps.max_qty == Decimal("49.998")
            ),
        },
        "dual_filter_offset_grid_compatible": {
            "lot_size": "min=0.003,max=1.003,step=0.004",
            "market_lot_size": "min=0.001,max=0.505,step=0.006",
            "intersected_min_qty": str(dual_offset_ok.min_qty),
            "intersected_max_qty": str(dual_offset_ok.max_qty),
            "intersected_step_size": str(dual_offset_ok.lot_step),
            "passed": (
                dual_offset_ok.min_qty == Decimal("0.007")
                and dual_offset_ok.lot_step == Decimal("0.012")
                and dual_offset_ok.max_qty == Decimal("0.499")
            ),
        },
        "dual_filter_offset_grid_incompatible_fail_closed": {
            "rejected": incompatible_rejected,
            "error": incompatible_error,
            "passed": incompatible_rejected,
        },
        "exact_min_qty_pass": {
            "evaluation": exact_min_qty_eval.as_dict(),
            "passed": (
                exact_min_qty_eval.admission_status == AdmissionStatus.ADMITTED
                and exact_min_qty_eval.rounded_qty == Decimal("0.001")
                and exact_min_qty_eval.lot_distortion == ZERO
            ),
        },
        "below_min_qty_no_round_up": {
            "evaluation": below_min_qty_eval.as_dict(),
            "passed": (
                below_min_qty_eval.admission_status == AdmissionStatus.REJECTED
                and below_min_qty_eval.reject_code == RejectCode.BELOW_MIN_QTY
                and below_min_qty_eval.rounded_qty == ZERO
            ),
        },
        "exact_25pct_distortion_pass": {
            "evaluation": dist_exact_25_pass.as_dict(),
            "passed": (
                dist_exact_25_pass.admission_status == AdmissionStatus.ADMITTED
                and dist_exact_25_pass.lot_distortion == Decimal("0.25")
            ),
        },
        "distortion_25_01pct_reject": {
            "evaluation": dist_2501_reject.as_dict(),
            "passed": (
                dist_2501_reject.admission_status == AdmissionStatus.REJECTED
                and dist_2501_reject.reject_code == RejectCode.LOT_DISTORTION_REJECT
                and dist_2501_reject.lot_distortion == Decimal("0.2501")
            ),
        },
        "historical_sol_no_backward_leak": {
            "before_2025_12_tick": str(sol_2025_11.tick_size) if sol_2025_11 else None,
            "at_2025_12_tick": str(sol_2025_12.tick_size) if sol_2025_12 else None,
            "passed": (
                sol_2025_11 is not None
                and sol_2025_12 is not None
                and sol_2025_11.tick_size == Decimal("0.001")
                and sol_2025_12.tick_size == Decimal("0.01")
            ),
        },
    }

    return {
        "schema": "r22.v21.exec_lab.filter_fixtures.v1",
        "pinned_proxy_commit": PINNED_FILTER_COMMIT,
        "pinned_proxy_terminal_filters": {
            sym: spec.as_dict() for sym, spec in PINNED_PROXY_TERMINAL_FILTERS.items()
        },
        "sensitivity_fixtures": {
            "BTCUSDT_MIN_NOTIONAL_100": BTCUSDT_MIN_NOTIONAL_100_FIXTURE.as_dict()
        },
        "historical_sol_schedule": [
            entry.as_dict() for entry in HISTORICAL_FILTER_SCHEDULES["SOLUSDT"].entries
        ],
        "offline_exchange_info_fixtures": fixtures,
        "small_account_feasibility_matrix": rows,
        "boundary_checks": boundary_checks,
        "all_boundary_checks_passed": all(
            bool(check["passed"]) for check in boundary_checks.values()
        ),
    }
