"""Causal point-in-time tradable universe, published venue status, hard ceilings, and slot validity.

V2 Separation of Concerns:
1. Mandatory PIT Venue Status (listing, halt, resumption, expiry, notice publication, instrument
   identity, and non-overridable hard last-active ceilings) is strictly separate from
2. Optional Feature / Signal Readiness (OI, spot, mark, funding feature freshness), which is
   strictly separate from
3. Actual Execution Slot Validity (one symmetric raw-5m predicate applied identically to entries,
   adds, trims, exits, both flip legs, safety reductions, and terminal flats).

Hard Last-Active Ceilings (vetoes only, never predictive signals, never caller-overridable):
- FTMUSDT:   1736154000000 (2025-01-06T09:00:00Z)
- MATICUSDT: 1725440100000 (2024-09-04T08:55:00Z)
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Literal

import pandas as pd

from .dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError, ScopeAuthorizationError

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


def evaluate_slot_execution_validity(
    *,
    symbol: str,
    action: ExecutionActionKind,
    decision_ms: int,
    release_ms: int,
    slot_open_ms: int,
    raw_5m_bar: Mapping[str, Any] | None,
    requested_abs_base_units: float,
    venue_registry: VenueStatusRegistry | None = None,
    expected_instrument_id: str | None = None,
    pit_slot_venue_ok: bool = True,
    pit_slot_reason: str = "active",
    pit_decision_venue_ok: bool = True,
    pit_decision_reason: str = "active",
    pit_release_venue_ok: bool = True,
    pit_release_reason: str = "active",
    max_participation: float = MAX_ACCOUNT_SLOT_PARTICIPATION,
) -> SlotExecutionValidity:
    """Single symmetric execution predicate for ALL actions (no caller override, no slot search).

    Applies identically to: enter, add, trim, exit, reverse_close, reverse_open, safety, terminal.
    Realized raw 5m volume is an ex-post feasibility check only; never resize in hindsight or retry.
    """
    if action not in VALID_EXECUTION_ACTIONS:
        raise ValueError(f"Unknown execution action: {action!r}")

    reasons: list[str] = []
    cap_breached = False
    missing_slot = False
    ceiling_vetoed = False

    sym = str(symbol)
    if sym in SELECTION_ONLY_SYMBOLS or sym not in DEV_24_SYMBOLS_SET:
        reasons.append("symbol_not_in_dev_24")

    dec = int(decision_ms)
    rel = int(release_ms)
    slot = int(slot_open_ms)
    req_units = float(requested_abs_base_units)

    if dec >= DEV_CUTOFF_MS or rel >= DEV_CUTOFF_MS or slot >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Execution timing violates strict < W: decision={dec}, release={rel}, slot={slot}"
        )
    if rel < dec:
        reasons.append("release_before_decision")
    if slot <= rel:
        reasons.append("slot_not_strictly_after_release")
    if not math.isfinite(req_units) or req_units <= 0.0:
        reasons.append("non_positive_requested_units")

    # Non-overridable hard ceiling veto applied symmetrically to BOTH sides and ALL actions.
    if is_after_hard_ceiling(sym, slot):
        ceiling_vetoed = True
        reasons.append("hard_last_active_ceiling_veto")

    # Mandatory PIT venue status checks at decision, release, and execution.
    if venue_registry is not None and sym in DEV_24_SYMBOLS_SET:
        # At decision and release: check status as of those respective timestamps (without ceiling
        # leaking into decision as a signal, except that post-ceiling execution is always vetoed).
        st_dec = venue_registry.status_at(
            sym, dec, asof_ms=dec, expected_instrument_id=expected_instrument_id, check_ceiling=False
        )
        st_rel = venue_registry.status_at(
            sym, rel, asof_ms=rel, expected_instrument_id=expected_instrument_id, check_ceiling=False
        )
        st_exec = venue_registry.status_at(
            sym, slot, asof_ms=slot, expected_instrument_id=expected_instrument_id, check_ceiling=True
        )
        if not st_dec.venue_tradable:
            reasons.append(f"venue_untradable_at_decision:{st_dec.reason}")
        if not st_rel.venue_tradable:
            reasons.append(f"venue_untradable_at_release:{st_rel.reason}")
        if not st_exec.venue_tradable:
            if st_exec.hard_ceiling_vetoed:
                ceiling_vetoed = True
            reasons.append(f"venue_untradable_at_execution:{st_exec.reason}")

    if not pit_decision_venue_ok:
        reasons.append(f"pit_venue_invalid_at_decision:{pit_decision_reason}")
    if not pit_release_venue_ok:
        reasons.append(f"pit_venue_invalid_at_release:{pit_release_reason}")
    if not pit_slot_venue_ok:
        reasons.append(f"pit_venue_invalid:{pit_slot_reason}")

    # Enforce hard finite positive participation ceiling <= 1% (never caller-relaxable).
    try:
        part_cap = float(max_participation)
    except (TypeError, ValueError):
        part_cap = float("nan")
    if not math.isfinite(part_cap) or part_cap <= 0.0:
        cap_breached = True
        reasons.append("invalid_participation_ceiling")
        eff_part_cap = 0.0
    elif part_cap > MAX_ACCOUNT_SLOT_PARTICIPATION + 1e-15:
        cap_breached = True
        reasons.append("participation_ceiling_exceeds_hard_limit")
        eff_part_cap = MAX_ACCOUNT_SLOT_PARTICIPATION
    else:
        eff_part_cap = part_cap

    exec_px: float | None = None
    raw_vol: float | None = None
    max_units: float | None = None

    if raw_5m_bar is None:
        missing_slot = True
        reasons.append("missing_raw_5m_slot")
    else:
        bar_open_ms = int(raw_5m_bar["open_ms"])
        bar_close_ms = int(raw_5m_bar.get("close_ms", bar_open_ms + 300_000))
        bar_avail_ms = int(raw_5m_bar.get("available_ms", bar_close_ms))
        if bar_open_ms != slot:
            missing_slot = True
            reasons.append("raw_5m_slot_timestamp_mismatch")
        if bar_open_ms % 300_000 != 0 or bar_close_ms != bar_open_ms + 300_000 or bar_avail_ms < bar_close_ms:
            reasons.append("invalid_raw_5m_clock")
        if bar_open_ms >= DEV_CUTOFF_MS or bar_avail_ms >= DEV_CUTOFF_MS:
            reasons.append("raw_5m_bar_availability_at_or_after_wall")

        op = float(raw_5m_bar.get("open", float("nan")))
        hi = float(raw_5m_bar.get("high", op))
        lo = float(raw_5m_bar.get("low", op))
        cl = float(raw_5m_bar.get("close", op))
        vol = float(raw_5m_bar.get("volume", float("nan")))

        ohlc_ok = (
            all(math.isfinite(x) and x > 0.0 for x in (op, hi, lo, cl))
            and hi >= max(op, cl) - 1e-12
            and lo <= min(op, cl) + 1e-12
            and hi >= lo - 1e-12
        )
        if not ohlc_ok:
            reasons.append("invalid_raw_5m_ohlc")
        else:
            exec_px = op

        if not math.isfinite(vol) or vol <= 0.0:
            reasons.append("zero_or_invalid_raw_5m_volume")
        else:
            raw_vol = vol
            max_units = eff_part_cap * vol
            if math.isfinite(req_units) and req_units > max_units + 1e-12:
                cap_breached = True
                reasons.append("capacity_limit_exceeded")

    dedup_reasons = tuple(dict.fromkeys(reasons))
    return SlotExecutionValidity(
        symbol=sym,
        slot_open_ms=slot,
        action=action,
        valid=len(dedup_reasons) == 0,
        executable_price=exec_px if len(dedup_reasons) == 0 else None,
        raw_5m_volume=raw_vol,
        max_account_base_units=max_units,
        requested_abs_base_units=req_units,
        capacity_breached=cap_breached,
        hard_ceiling_vetoed=ceiling_vetoed,
        missing_slot=missing_slot,
        reasons=dedup_reasons,
    )


def _normalize_frame(
    df: pd.DataFrame, *, ts_col: str, offset_ms: int, decision_ms: int | None
) -> pd.DataFrame:
    out = df.copy()
    if "available_ms" not in out.columns:
        out["available_ms"] = out[ts_col] + offset_ms
    out = out.loc[out["available_ms"] < DEV_CUTOFF_MS]
    if decision_ms is not None:
        out = out.loc[out["available_ms"] <= int(decision_ms)]
    return (
        out.sort_values("available_ms")
        .drop_duplicates("available_ms", keep="last")
        .reset_index(drop=True)
    )


def _causal_staleness(
    eval_ms: pd.Series,
    ref_df: pd.DataFrame,
    *,
    ts_col: str,
    offset_ms: int,
    value_col: str,
    max_stale_ms: int,
    decision_ms: int | None,
) -> pd.Series:
    if ref_df.empty:
        return pd.Series(True, index=eval_ms.index)
    ref = _normalize_frame(ref_df, ts_col=ts_col, offset_ms=offset_ms, decision_ms=decision_ms)
    ref = ref.loc[pd.to_numeric(ref[value_col], errors="coerce").notna(), ["available_ms"]].copy()
    if ref.empty:
        return pd.Series(True, index=eval_ms.index)
    ref["ref_avail_ms"] = ref["available_ms"]
    left = pd.DataFrame({"available_ms": eval_ms.astype("int64")}).sort_values("available_ms")
    merged = pd.merge_asof(
        left, ref[["available_ms", "ref_avail_ms"]], on="available_ms", direction="backward"
    )
    age = merged["available_ms"] - merged["ref_avail_ms"]
    stale = age.isna() | (age > max_stale_ms)
    return stale.set_axis(left.index).reindex(eval_ms.index)


def build_pit_tradable_mask(
    perp_df: pd.DataFrame,
    *,
    oi_df: pd.DataFrame | None = None,
    spot_df: pd.DataFrame | None = None,
    eval_ms: Sequence[int] | pd.Series | None = None,
    lookback_bars: int = 288,
    min_active_frac: float = 0.5,
    min_frozen_bars: int = 2,
    max_bar_stale_ms: int = 3_600_000,
    max_oi_stale_ms: int = 3_600_000,
    max_spot_stale_ms: int = 3_600_000,
    decision_ms: int | None = None,
    symbol: str | None = None,
) -> pd.DataFrame:
    """Return causal PIT tradability (available_ms, tradable, reason) with zero future peeking."""
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS} (strict < W required)"
        )
    if lookback_bars < 1:
        raise ValueError("lookback_bars must be >= 1")
    if symbol is not None:
        assert_dev_24_symbol(symbol)

    perp = (
        _normalize_frame(perp_df, ts_col="open_ms", offset_ms=300_000, decision_ms=decision_ms)
        if not perp_df.empty
        else pd.DataFrame(columns=["available_ms", "open_ms", "volume", "high", "low", "close"])
    )
    if eval_ms is None:
        grid = perp["available_ms"].astype("int64")
    else:
        grid = pd.Series(list(eval_ms), dtype="int64")
        grid = grid.loc[grid < DEV_CUTOFF_MS]
        if decision_ms is not None:
            grid = grid.loc[grid <= int(decision_ms)]
        grid = grid.sort_values().drop_duplicates().reset_index(drop=True)

    if grid.empty:
        return pd.DataFrame(columns=["available_ms", "tradable", "reason"])

    if perp.empty:
        return pd.DataFrame({"available_ms": grid, "tradable": False, "reason": "pre_listing"})

    vol = pd.to_numeric(perp["volume"], errors="coerce").fillna(0.0)
    hi = pd.to_numeric(perp["high"], errors="coerce")
    lo = pd.to_numeric(perp["low"], errors="coerce")
    active_vol = (vol > 0.0).astype("float64")
    roll_active = active_vol.rolling(lookback_bars, min_periods=1).mean()
    roll_hi = hi.rolling(lookback_bars, min_periods=1).max()
    roll_lo = lo.rolling(lookback_bars, min_periods=1).min()
    bar_count = vol.rolling(lookback_bars, min_periods=1).count()

    perp_flags = pd.DataFrame(
        {
            "available_ms": perp["available_ms"].astype("int64"),
            "perp_avail_ms": perp["available_ms"].astype("int64"),
            "perp_open_ms": pd.to_numeric(perp["open_ms"], errors="coerce").astype("int64")
            if "open_ms" in perp.columns
            else (perp["available_ms"].astype("int64") - 300_000),
            "zero_vol_stale": roll_active < min_active_frac,
            "frozen_tail": (bar_count >= min_frozen_bars) & (roll_hi <= roll_lo),
        }
    )
    aligned = pd.merge_asof(
        pd.DataFrame({"available_ms": grid}),
        perp_flags,
        on="available_ms",
        direction="backward",
    )
    pre_listing = aligned["perp_avail_ms"].isna()
    bar_gap_stale = (~pre_listing) & (
        (aligned["available_ms"] - aligned["perp_avail_ms"]) > max_bar_stale_ms
    )
    zero_vol = aligned["zero_vol_stale"].fillna(False).astype(bool) | bar_gap_stale
    frozen = aligned["frozen_tail"].fillna(False).astype(bool)

    missing_oi = (
        _causal_staleness(
            grid,
            oi_df,
            ts_col="create_time_ms",
            offset_ms=300_000,
            value_col="sum_open_interest",
            max_stale_ms=max_oi_stale_ms,
            decision_ms=decision_ms,
        )
        if oi_df is not None
        else pd.Series(False, index=grid.index)
    )
    spot_stale = (
        _causal_staleness(
            grid,
            spot_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="volume",
            max_stale_ms=max_spot_stale_ms,
            decision_ms=decision_ms,
        )
        if spot_df is not None
        else pd.Series(False, index=grid.index)
    )

    reason = pd.Series("active", index=grid.index, dtype="object")
    reason.loc[spot_stale] = "missing_spot"
    reason.loc[missing_oi] = "missing_oi"
    reason.loc[frozen] = "frozen_tail"
    reason.loc[zero_vol] = "zero_vol_stale"
    reason.loc[pre_listing] = "pre_listing"
    if symbol is not None and symbol in HARD_LAST_ACTIVE_SLOT_OPEN_MS:
        ceil_open = HARD_LAST_ACTIVE_SLOT_OPEN_MS[symbol]
        # Any bar whose open_ms > hard ceiling (i.e. available_ms > ceil_open + 300_000) is vetoed.
        past_ceil = grid > (ceil_open + 300_000)
        reason.loc[past_ceil] = "hard_last_active_ceiling_veto"

    return pd.DataFrame({"available_ms": grid, "tradable": reason == "active", "reason": reason})


def build_pit_venue_and_feature_status_v2(
    symbol: str,
    perp_df: pd.DataFrame,
    *,
    oi_df: pd.DataFrame | None = None,
    spot_df: pd.DataFrame | None = None,
    mark_df: pd.DataFrame | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    eval_ms: Sequence[int] | pd.Series | None = None,
    lookback_bars: int = 288,
    min_active_frac: float = 0.5,
    min_frozen_bars: int = 2,
    max_bar_stale_ms: int = 3_600_000,
    max_oi_stale_ms: int = 3_600_000,
    max_spot_stale_ms: int = 3_600_000,
    max_mark_stale_ms: int = 300_000,
    decision_ms: int | None = None,
) -> pd.DataFrame:
    """V2 status table strictly separating PIT venue tradability from optional feature readiness."""
    sym = assert_dev_24_symbol(symbol)
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )
    # Fail closed if raw inputs violate strict < W.
    for name, frame_df in (
        ("perp_df", perp_df),
        ("oi_df", oi_df),
        ("spot_df", spot_df),
        ("mark_df", mark_df),
    ):
        if frame_df is not None and not frame_df.empty and "available_ms" in frame_df.columns:
            max_av = int(pd.to_numeric(frame_df["available_ms"], errors="raise").max())
            if max_av >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(
                    f"{name} contains available_ms={max_av} >= W={DEV_CUTOFF_MS}"
                )

    venue_only = build_pit_tradable_mask(
        perp_df,
        oi_df=None,
        spot_df=None,
        eval_ms=eval_ms,
        lookback_bars=lookback_bars,
        min_active_frac=min_active_frac,
        min_frozen_bars=min_frozen_bars,
        max_bar_stale_ms=max_bar_stale_ms,
        decision_ms=decision_ms,
        symbol=sym,
    )
    if venue_only.empty:
        return pd.DataFrame(
            columns=[
                "available_ms",
                "venue_tradable",
                "venue_reason",
                "hard_ceiling_vetoed",
                "oi_ready",
                "spot_ready",
                "mark_ready",
                "full_feature_ready",
            ]
        )

    grid = venue_only["available_ms"]
    venue_tradable = venue_only["tradable"].copy()
    venue_reason = venue_only["reason"].copy()
    hard_veto = venue_reason == "hard_last_active_ceiling_veto"

    if venue_registry is not None:
        reg_ok: list[bool] = []
        reg_reasons: list[str] = []
        reg_vetoes: list[bool] = []
        for ts_val in grid.tolist():
            snap = venue_registry.status_at(sym, int(ts_val), asof_ms=int(ts_val), check_ceiling=False)
            # Also apply ceiling against the bar open (ts_val - 300_000 for 5m close)
            ceil_v = is_after_hard_ceiling(sym, int(ts_val) - 300_000)
            ok = snap.venue_tradable and not ceil_v
            reg_ok.append(ok)
            reg_vetoes.append(ceil_v or snap.hard_ceiling_vetoed)
            reg_reasons.append("hard_last_active_ceiling_veto" if ceil_v else snap.reason)
        reg_ok_s = pd.Series(reg_ok, index=grid.index)
        reg_veto_s = pd.Series(reg_vetoes, index=grid.index)
        reg_reason_s = pd.Series(reg_reasons, index=grid.index, dtype="object")
        override_mask = ~reg_ok_s
        venue_tradable = venue_tradable & reg_ok_s
        hard_veto = hard_veto | reg_veto_s
        venue_reason = venue_reason.where(~override_mask, reg_reason_s)

    oi_ready = (
        ~_causal_staleness(
            grid,
            oi_df,
            ts_col="create_time_ms",
            offset_ms=300_000,
            value_col="sum_open_interest",
            max_stale_ms=max_oi_stale_ms,
            decision_ms=decision_ms,
        )
        if oi_df is not None
        else pd.Series(False, index=grid.index)
    )
    spot_ready = (
        ~_causal_staleness(
            grid,
            spot_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="volume",
            max_stale_ms=max_spot_stale_ms,
            decision_ms=decision_ms,
        )
        if spot_df is not None
        else pd.Series(False, index=grid.index)
    )
    mark_ready = (
        ~_causal_staleness(
            grid,
            mark_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="close",
            max_stale_ms=max_mark_stale_ms,
            decision_ms=decision_ms,
        )
        if mark_df is not None
        else pd.Series(False, index=grid.index)
    )

    full_feature_ready = venue_tradable & (oi_ready if oi_df is not None else True) & (
        spot_ready if spot_df is not None else True
    ) & (mark_ready if mark_df is not None else True)

    return pd.DataFrame(
        {
            "available_ms": grid,
            "venue_tradable": venue_tradable.astype(bool),
            "venue_reason": venue_reason,
            "hard_ceiling_vetoed": hard_veto.astype(bool),
            "oi_ready": oi_ready.astype(bool),
            "spot_ready": spot_ready.astype(bool),
            "mark_ready": mark_ready.astype(bool),
            "full_feature_ready": full_feature_ready.astype(bool),
        }
    )
