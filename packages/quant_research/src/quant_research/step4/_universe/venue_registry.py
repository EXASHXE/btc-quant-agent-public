"""DEV_24 universe constants, hard ceilings, venue lifecycle dataclasses, and VenueStatusRegistry."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Literal

from ..dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError, ScopeAuthorizationError

CORE_4_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "LINKUSDT", "SOLUSDT")
PIT_BACKFILL_20_SYMBOLS: tuple[str, ...] = (
    "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT",
    "AVAXUSDT", "BCHUSDT", "BNBUSDT", "DOGEUSDT", "DOTUSDT",
    "ETCUSDT", "FILUSDT", "FTMUSDT", "LTCUSDT", "MATICUSDT",
    "NEARUSDT", "OPUSDT", "SUIUSDT", "UNIUSDT", "XRPUSDT",
)
DEV_24_SYMBOLS: tuple[str, ...] = tuple(sorted(CORE_4_SYMBOLS + PIT_BACKFILL_20_SYMBOLS))
DEV_24_SYMBOLS_SET: frozenset[str] = frozenset(DEV_24_SYMBOLS)
SELECTION_ONLY_SYMBOLS: tuple[str, ...] = ("HYPEUSDT",)

# Immutable hard last permissible raw 5m slot open (ms, inclusive).
# Vetoes ONLY; never signals; never overridable by callers or coarse masks.
HARD_LAST_ACTIVE_SLOT_OPEN_MS: Mapping[str, int] = MappingProxyType(
    {
        "FTMUSDT": 1736154000000,    # 2025-01-06T09:00:00Z
        "MATICUSDT": 1725440100000,  # 2024-09-04T08:55:00Z
    }
)
MAX_ACCOUNT_SLOT_PARTICIPATION: float = 0.01  # <= 1% of raw 5m perp base volume ex post

VenueStatusCode = Literal[
    "PRE_LISTING",
    "ACTIVE",
    "HALTED",
    "SUSPENDED",
    "DELISTING_NOTICE",
    "EXPIRED",
    "DELISTED",
    "SETTLED",
]
ExecutionActionKind = Literal[
    "enter",
    "add",
    "trim",
    "exit",
    "reverse_close",
    "reverse_open",
    "safety",
    "terminal",
]
VALID_EXECUTION_ACTIONS: frozenset[str] = frozenset(
    {
        "enter",
        "add",
        "trim",
        "exit",
        "reverse_close",
        "reverse_open",
        "safety",
        "terminal",
    }
)
TRADABLE_VENUE_STATUSES: frozenset[str] = frozenset({"ACTIVE", "DELISTING_NOTICE"})
NON_TRADABLE_VENUE_STATUSES: frozenset[str] = frozenset(
    {"PRE_LISTING", "HALTED", "SUSPENDED", "EXPIRED", "DELISTED", "SETTLED"}
)


def default_instrument_id(symbol: str) -> str:
    return f"binance_usdm:{symbol}"


def hard_ceiling_for_symbol(symbol: str) -> int | None:
    """Return immutable last permissible raw 5m slot open (ms, inclusive) or None."""
    return HARD_LAST_ACTIVE_SLOT_OPEN_MS.get(str(symbol))


def is_after_hard_ceiling(symbol: str, slot_open_ms: int) -> bool:
    """Return True iff slot_open_ms strictly exceeds the symbol's hard last-active ceiling."""
    ceil = HARD_LAST_ACTIVE_SLOT_OPEN_MS.get(str(symbol))
    return ceil is not None and int(slot_open_ms) > ceil


def assert_dev_24_symbol(symbol: str) -> str:
    sym = str(symbol)
    if sym in SELECTION_ONLY_SYMBOLS:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is excluded from DEV_24_SYMBOLS")
    if sym not in DEV_24_SYMBOLS_SET:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is not in DEV_24_SYMBOLS")
    return sym


@dataclass(frozen=True, slots=True)
class VenueStatusEvent:
    """Causal published venue lifecycle record (listing, halt, resumption, notice, expiry)."""

    symbol: str
    effective_ms: int
    published_ms: int
    status: VenueStatusCode
    instrument_id: str = ""
    unwind_deadline_ms: int | None = None
    reason: str = ""
    source_hash: str = ""

    def __post_init__(self) -> None:
        sym = assert_dev_24_symbol(self.symbol)
        if not self.instrument_id:
            object.__setattr__(self, "instrument_id", default_instrument_id(sym))
        if int(self.published_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"VenueStatusEvent published_ms={self.published_ms} >= W={DEV_CUTOFF_MS}"
            )
        if int(self.effective_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"VenueStatusEvent effective_ms={self.effective_ms} >= W={DEV_CUTOFF_MS}"
            )


@dataclass(frozen=True, slots=True)
class VenueSettlementSpec:
    """Documented non-fill venue settlement specification (time, price, funding treatment)."""

    symbol: str
    settlement_ms: int
    settlement_price: float
    published_ms: int
    funding_treatment: Literal["STOP_AT_SETTLEMENT", "STOP_AT_LAST_ACTIVE"] = "STOP_AT_SETTLEMENT"
    instrument_id: str = ""
    provenance_id: str = ""
    source_hash: str = ""

    def __post_init__(self) -> None:
        sym = assert_dev_24_symbol(self.symbol)
        if not self.instrument_id:
            object.__setattr__(self, "instrument_id", default_instrument_id(sym))
        if int(self.settlement_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"VenueSettlementSpec settlement_ms={self.settlement_ms} >= W={DEV_CUTOFF_MS}"
            )
        if int(self.published_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"VenueSettlementSpec published_ms={self.published_ms} >= W={DEV_CUTOFF_MS}"
            )
        px = float(self.settlement_price)
        if not math.isfinite(px) or px <= 0.0:
            raise ValueError(f"Invalid settlement_price={self.settlement_price}")
        if self.funding_treatment not in ("STOP_AT_SETTLEMENT", "STOP_AT_LAST_ACTIVE"):
            raise ValueError(f"Unknown funding_treatment={self.funding_treatment!r}")
        if not self.provenance_id:
            raise ValueError("VenueSettlementSpec requires non-empty provenance_id")


@dataclass(frozen=True, slots=True)
class VenueStatusSnapshot:
    """Point-in-time venue lifecycle snapshot at (query_ms, asof_ms)."""

    symbol: str
    instrument_id: str
    query_ms: int
    asof_ms: int
    status: VenueStatusCode
    venue_tradable: bool
    notice_active: bool
    unwind_deadline_ms: int | None
    hard_ceiling_vetoed: bool
    reason: str
    published_ms: int | None


@dataclass(frozen=True, slots=True)
class FeatureReadinessSnapshot:
    """Optional signal/feature readiness at asof_ms (strictly separate from venue tradability)."""

    symbol: str
    asof_ms: int
    perp_bar_ready: bool
    oi_ready: bool
    spot_ready: bool
    mark_ready: bool
    funding_signal_ready: bool
    missing_optional_features: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SlotExecutionValidity:
    """Outcome of the single symmetric raw-5m execution predicate."""

    symbol: str
    slot_open_ms: int
    action: str
    valid: bool
    executable_price: float | None
    raw_5m_volume: float | None
    max_account_base_units: float | None
    requested_abs_base_units: float
    capacity_breached: bool
    hard_ceiling_vetoed: bool
    missing_slot: bool
    reasons: tuple[str, ...]


class VenueStatusRegistry:
    """Causal registry of published venue statuses and documented non-fill settlements."""

    def __init__(
        self,
        events: Sequence[VenueStatusEvent] = (),
        settlements: Sequence[VenueSettlementSpec] = (),
        *,
        default_status: VenueStatusCode = "ACTIVE",
    ) -> None:
        self._default_status: VenueStatusCode = default_status
        self._events_by_symbol: dict[str, tuple[VenueStatusEvent, ...]] = {}
        grouped_ev: dict[str, list[VenueStatusEvent]] = {}
        for ev in events:
            grouped_ev.setdefault(ev.symbol, []).append(ev)
        for sym, ev_list in grouped_ev.items():
            ev_list.sort(key=lambda e: (e.effective_ms, e.published_ms, e.status))
            self._events_by_symbol[sym] = tuple(ev_list)

        self._settlements_by_symbol: dict[str, tuple[VenueSettlementSpec, ...]] = {}
        grouped_st: dict[str, list[VenueSettlementSpec]] = {}
        for st in settlements:
            grouped_st.setdefault(st.symbol, []).append(st)
        for sym, st_list in grouped_st.items():
            st_list.sort(key=lambda s: (s.settlement_ms, s.published_ms))
            self._settlements_by_symbol[sym] = tuple(st_list)

    def status_at(
        self,
        symbol: str,
        query_ms: int,
        *,
        asof_ms: int | None = None,
        expected_instrument_id: str | None = None,
        check_ceiling: bool = True,
    ) -> VenueStatusSnapshot:
        """Evaluate published venue status at query_ms using only events published <= asof_ms."""
        sym = assert_dev_24_symbol(symbol)
        eff_asof = int(query_ms) if asof_ms is None else int(asof_ms)
        q_ms = int(query_ms)
        if q_ms >= DEV_CUTOFF_MS or eff_asof >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Venue status query violates strict < W: query_ms={q_ms}, asof_ms={eff_asof}"
            )

        events = self._events_by_symbol.get(sym, ())
        known = [e for e in events if e.published_ms <= eff_asof]
        effective = [e for e in known if e.effective_ms <= q_ms]

        if effective:
            latest = effective[-1]
            status: VenueStatusCode = latest.status
            inst_id = latest.instrument_id
            reason = latest.reason or latest.status.lower()
            pub_ms: int | None = latest.published_ms
            unwind_dl = latest.unwind_deadline_ms
        elif known:
            # Known future listing/activation exists, so before its effective_ms symbol is pre_listing.
            status = "PRE_LISTING"
            inst_id = known[0].instrument_id
            reason = "pre_listing"
            pub_ms = None
            unwind_dl = None
        else:
            status = self._default_status
            inst_id = default_instrument_id(sym)
            reason = "active" if status == "ACTIVE" else status.lower()
            pub_ms = None
            unwind_dl = None

        # Notice is active ONLY if a notice/unwind deadline was actually published <= asof_ms.
        notice_events = [
            e
            for e in known
            if e.status == "DELISTING_NOTICE" or e.unwind_deadline_ms is not None
        ]
        notice_active = len(notice_events) > 0
        if notice_active and unwind_dl is None:
            unwind_dl = notice_events[-1].unwind_deadline_ms

        inst_mismatch = (
            expected_instrument_id is not None and inst_id != str(expected_instrument_id)
        )
        # Documented settlement terminates tradability for that instrument at/after settlement_ms.
        # At decision/release (check_ceiling=False) gate by published_ms <= eff_asof to preserve causality;
        # at physical execution (check_ceiling=True) enforce settlement_ms <= q_ms unconditionally.
        target_inst = str(expected_instrument_id) if expected_instrument_id is not None else inst_id
        settled_spec: VenueSettlementSpec | None = None
        for spec in self._settlements_by_symbol.get(sym, ()):
            if spec.instrument_id == target_inst and int(spec.settlement_ms) <= q_ms and (
                check_ceiling or int(spec.published_ms) <= eff_asof
            ):
                settled_spec = spec
                break
        if settled_spec is not None:
            status = "SETTLED"
            reason = f"instrument_settled:{settled_spec.provenance_id}"
            if int(settled_spec.published_ms) <= eff_asof:
                pub_ms = int(settled_spec.published_ms)

        ceiling_vetoed = bool(check_ceiling and is_after_hard_ceiling(sym, q_ms))
        tradable = (
            status in TRADABLE_VENUE_STATUSES
            and not ceiling_vetoed
            and not inst_mismatch
        )
        if inst_mismatch:
            reason = f"instrument_identity_mismatch:{inst_id}!={expected_instrument_id}"
        elif ceiling_vetoed and settled_spec is None:
            reason = "hard_last_active_ceiling_veto"

        return VenueStatusSnapshot(
            symbol=sym,
            instrument_id=inst_id,
            query_ms=q_ms,
            asof_ms=eff_asof,
            status=status,
            venue_tradable=tradable,
            notice_active=notice_active,
            unwind_deadline_ms=unwind_dl,
            hard_ceiling_vetoed=ceiling_vetoed,
            reason=reason,
            published_ms=pub_ms,
        )

    def has_known_notice(self, symbol: str, decision_ms: int) -> bool:
        """Return True iff a delisting/unwind notice was published <= decision_ms."""
        snap = self.status_at(symbol, decision_ms, asof_ms=decision_ms, check_ceiling=False)
        return snap.notice_active

    def settlement_for(
        self,
        symbol: str,
        at_ms: int,
        *,
        instrument_id: str | None = None,
    ) -> VenueSettlementSpec | None:
        """Return documented non-fill settlement effective at <= at_ms (strictly < W)."""
        sym = assert_dev_24_symbol(symbol)
        if int(at_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(f"Settlement query at_ms={at_ms} >= W={DEV_CUTOFF_MS}")
        for spec in self._settlements_by_symbol.get(sym, ()):
            if spec.settlement_ms <= int(at_ms) and (
                instrument_id is None or spec.instrument_id == instrument_id
            ):
                return spec
        return None

    def next_settlement_for(
        self,
        symbol: str,
        from_ms: int,
        *,
        instrument_id: str | None = None,
    ) -> VenueSettlementSpec | None:
        """Return earliest documented non-fill settlement with settlement_ms >= from_ms."""
        sym = assert_dev_24_symbol(symbol)
        if int(from_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(f"Settlement query from_ms={from_ms} >= W={DEV_CUTOFF_MS}")
        for spec in self._settlements_by_symbol.get(sym, ()):
            if spec.settlement_ms >= int(from_ms) and (
                instrument_id is None or spec.instrument_id == instrument_id
            ):
                return spec
        return None

    def funding_cutoff_for_settlement(
        self,
        spec: VenueSettlementSpec,
    ) -> tuple[int | None, str | None]:
        """Return (cutoff_ms, unknown_reason) governing funding accrual up to a venue settlement."""
        if spec.funding_treatment == "STOP_AT_SETTLEMENT":
            return int(spec.settlement_ms), None
        if spec.funding_treatment == "STOP_AT_LAST_ACTIVE":
            candidates: list[int] = []
            ceil = hard_ceiling_for_symbol(spec.symbol)
            if ceil is not None and ceil <= int(spec.settlement_ms):
                candidates.append(int(ceil))
            # Derive last-active cutoff from the unbroken terminal non-tradable interval
            # leading into spec.settlement_ms; resolved historical halts followed by ACTIVE do not apply.
            rel_events = [
                ev
                for ev in self._events_by_symbol.get(spec.symbol, ())
                if ev.instrument_id == spec.instrument_id and int(ev.effective_ms) <= int(spec.settlement_ms)
            ]
            if rel_events and rel_events[-1].status in NON_TRADABLE_VENUE_STATUSES:
                terminal_run_start = int(rel_events[-1].effective_ms)
                for ev in reversed(rel_events[:-1]):
                    if ev.status in NON_TRADABLE_VENUE_STATUSES:
                        terminal_run_start = int(ev.effective_ms)
                    else:
                        break
                candidates.append(terminal_run_start)
            if candidates:
                return min(candidates), None
            return None, "unknown_stop_at_last_active_cutoff"
        return None, f"unknown_funding_treatment:{spec.funding_treatment}"

    def terminal_non_tradable_ms(
        self,
        symbol: str,
        from_ms: int,
        *,
        instrument_id: str | None = None,
    ) -> int | None:
        """Return earliest terminal EXPIRED/DELISTED/SETTLED effective_ms >= from_ms, if any."""
        sym = assert_dev_24_symbol(symbol)
        for ev in self._events_by_symbol.get(sym, ()):
            if (
                ev.status in ("EXPIRED", "DELISTED", "SETTLED")
                and int(ev.effective_ms) >= int(from_ms)
                and (instrument_id is None or ev.instrument_id == instrument_id)
            ):
                return int(ev.effective_ms)
        return None

    def registry_digest(self) -> str:
        payload = {
            "default_status": self._default_status,
            "hard_ceilings": dict(HARD_LAST_ACTIVE_SLOT_OPEN_MS),
            "events": {
                k: [asdict(e) for e in v] for k, v in sorted(self._events_by_symbol.items())
            },
            "settlements": {
                k: [asdict(s) for s in v] for k, v in sorted(self._settlements_by_symbol.items())
            },
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
