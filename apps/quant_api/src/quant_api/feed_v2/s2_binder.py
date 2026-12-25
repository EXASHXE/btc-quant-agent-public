"""S2 exogenous snapshot builder (P1-R1 + F6 causality) and live venue_rules_sync filter binder."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.execution_kernel import (
    EffectiveFilterSpec,
    FilterResolutionError,
    SymbolMarginBracketSpec,
    TermBasis,
    VenueRulesSnapshot,
    load_venue_rules_snapshot,
    save_venue_rules_snapshot,
)
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    REQUIRED_S2_SERIES_WAVE0,
    S2SeriesPointV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import canonical_sha256, require_exact_int
from quant_core.strategy_v2 import parse_strict_decimal
from quant_transport.routes import SYMBOLS, parse_symbols

from ..exogenous_feed import EXOGENOUS_SCHEMA_VERSION
from ..venue_rules_sync import build_snapshot_from_payloads
from .parsers import _loads_no_float


def build_s2_snapshot_from_cache(
    cache_doc: Mapping[str, Any] | None,
    *,
    as_of_ms: int,
    required_series: Sequence[str] = REQUIRED_S2_SERIES_WAVE0,
    extra_series: Sequence[str] = (),
    max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
) -> tuple[S2SnapshotV2, dict[str, Any]]:
    """Build a P1-R1 verified ``S2SnapshotV2`` from an ``EXOGENOUS_S2_LIVE_V1`` cache document.

    Enforces:
      - ``0 <= available_ms <= fetched_ms <= updated_ms`` (legacy points missing ``fetched_ms``
        or violating provenance order are rejected fail-closed).
      - Strict causality on BOTH publication and acquisition: ``available_ms <= as_of_ms``
        AND ``fetched_ms <= as_of_ms`` (cached points available before cutoff but acquired
        after cutoff are excluded until ``as_of_ms >= fetched_ms``).
      - Deterministic freshness evaluation under ``max_staleness_ms`` (default ``120h``).
      - Zero Python ``float`` values anywhere in snapshot or status payload.
    """
    require_exact_int(as_of_ms, "as_of_ms", minimum=1)
    require_exact_int(max_staleness_ms, "max_staleness_ms", minimum=1)
    req_tuple = tuple(required_series)
    target_keys = tuple(dict.fromkeys((*req_tuple, *extra_series)))

    dropped_unverified: dict[str, int] = {k: 0 for k in target_keys}
    dropped_future: dict[str, int] = {k: 0 for k in target_keys}
    dropped_future_acquisition: dict[str, int] = {k: 0 for k in target_keys}
    source_errors: dict[str, str] = {}
    series_points: dict[str, tuple[S2SeriesPointV2, ...]] = {k: () for k in target_keys}

    valid_doc = (
        isinstance(cache_doc, Mapping)
        and cache_doc.get("schema_version") == EXOGENOUS_SCHEMA_VERSION
        and type(cache_doc.get("updated_ms")) is int
        and cache_doc["updated_ms"] >= 0
        and isinstance(cache_doc.get("series"), Mapping)
    )

    if valid_doc:
        assert cache_doc is not None
        updated_ms: int = cache_doc["updated_ms"]
        raw_series = cache_doc["series"]
        raw_status = cache_doc.get("source_status")
        status_map = raw_status if isinstance(raw_status, Mapping) else {}

        for key in target_keys:
            st = status_map.get(key)
            source_label = ""
            if isinstance(st, Mapping):
                raw_src = st.get("source")
                if type(raw_src) is str:
                    source_label = raw_src[:128]
                if st.get("ok") is False and st.get("error"):
                    source_errors[key] = str(st["error"])[:256]

            raw_pts = raw_series.get(key, ())
            if not isinstance(raw_pts, Sequence) or isinstance(raw_pts, (str, bytes)):
                continue

            by_avail: dict[int, S2SeriesPointV2] = {}
            for pt in raw_pts:
                if not isinstance(pt, Mapping):
                    dropped_unverified[key] += 1
                    continue
                avail = pt.get("available_ms")
                fetched = pt.get("fetched_ms")
                raw_val = pt.get("value")
                # Astra P1-R1 fail-closed provenance order check (rejects legacy missing fetched_ms).
                if (
                    type(avail) is not int
                    or type(fetched) is not int
                    or not (0 <= avail <= fetched <= updated_ms)
                ):
                    dropped_unverified[key] += 1
                    continue
                if avail > as_of_ms:
                    dropped_future[key] += 1
                    continue
                if fetched > as_of_ms:
                    dropped_future[key] += 1
                    dropped_future_acquisition[key] += 1
                    continue
                try:
                    val = parse_strict_decimal(raw_val, f"s2.{key}.value")
                except Exception:  # noqa: BLE001
                    dropped_unverified[key] += 1
                    continue
                assert val is not None
                by_avail[avail] = S2SeriesPointV2(
                    available_ms=avail,
                    fetched_ms=fetched,
                    updated_ms=updated_ms,
                    value=val,
                    source=source_label,
                )
            series_points[key] = tuple(by_avail[t] for t in sorted(by_avail))

    snapshot = S2SnapshotV2(
        as_of_ms=as_of_ms,
        series=series_points,
        max_staleness_ms=max_staleness_ms,
    )

    fresh_series: list[str] = []
    stale_series: list[str] = []
    unavailable_series: list[str] = []
    per_series_status: dict[str, str] = {}

    for key in req_tuple:
        latest = snapshot.latest_fresh(key, as_of_ms)
        if latest is not None:
            per_series_status[key] = "AVAILABLE"
            fresh_series.append(key)
        elif snapshot.series.get(key):
            per_series_status[key] = "STALE"
            stale_series.append(key)
        else:
            per_series_status[key] = "UNAVAILABLE"
            unavailable_series.append(key)

    status_summary: dict[str, Any] = {
        "as_of_ms": as_of_ms,
        "max_staleness_ms": max_staleness_ms,
        "cache_valid": bool(valid_doc),
        "all_required_fresh": len(fresh_series) == len(req_tuple),
        "fresh_series": fresh_series,
        "stale_series": stale_series,
        "unavailable_series": unavailable_series,
        "series_status": per_series_status,
        "dropped_unverified_counts": dropped_unverified,
        "dropped_future_counts": dropped_future,
        "dropped_future_acquisition_counts": dropped_future_acquisition,
        "source_errors": source_errors,
    }
    return snapshot, status_summary


class VenueRulesFilterBinder:
    """Live venue_rules_sync.py binding for exchangeInfo + optional leverageBracket resolution."""

    def __init__(
        self,
        *,
        symbols: Sequence[str] = SYMBOLS,
        ttl_ms: int = 900_000,
        snapshot_path: Path | None = None,
        leverage_brackets_payload: Any = None,
        leverage_brackets_path: Path | None = None,
        leverage_brackets_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.symbols = parse_symbols(list(symbols))
        self.ttl_ms = require_exact_int(ttl_ms, "ttl_ms", minimum=1)
        self.snapshot_path = Path(snapshot_path) if snapshot_path is not None else None
        self._leverage_brackets_payload = leverage_brackets_payload
        self._leverage_brackets_path = (
            Path(leverage_brackets_path) if leverage_brackets_path is not None else None
        )
        self._leverage_brackets_provider = leverage_brackets_provider
        self._observed_ms: int | None = None
        self._snapshot: VenueRulesSnapshot | None = None
        self._snapshot_sha256: str | None = None

    @property
    def current_snapshot(self) -> VenueRulesSnapshot | None:
        return self._snapshot

    @property
    def current_snapshot_sha256(self) -> str | None:
        return self._snapshot_sha256

    def _resolve_leverage_brackets(self) -> Any:
        if self._leverage_brackets_provider is not None:
            return self._leverage_brackets_provider()
        if self._leverage_brackets_payload is not None:
            return self._leverage_brackets_payload
        if self._leverage_brackets_path is not None and self._leverage_brackets_path.is_file():
            return _loads_no_float(self._leverage_brackets_path.read_text(encoding="utf-8"))
        return None

    def refresh_from_exchange_info(
        self,
        exchange_info: Mapping[str, Any],
        *,
        observed_ms: int,
        leverage_brackets: Any = None,
        source_origin: str = "binance_usdm_public_exchange_info",
        term_basis: TermBasis = TermBasis.VERIFIED_EXCHANGE_SPEC,
    ) -> VenueRulesSnapshot:
        require_exact_int(observed_ms, "observed_ms", minimum=1)
        if not isinstance(exchange_info, Mapping) or not isinstance(
            exchange_info.get("symbols"), list
        ):
            raise FilterResolutionError("INVALID_EXCHANGE_INFO_SCHEMA")

        # Require every active symbol to be present exactly once and in TRADING status.
        rows = exchange_info["symbols"]
        for sym in self.symbols:
            matches = [r for r in rows if isinstance(r, Mapping) and r.get("symbol") == sym]
            if len(matches) != 1 or matches[0].get("status") != "TRADING":
                raise FilterResolutionError(f"SYMBOL_NOT_TRADING:{sym}")

        brackets = (
            self._resolve_leverage_brackets() if leverage_brackets is None else leverage_brackets
        )
        snapshot = build_snapshot_from_payloads(
            exchange_info,
            leverage_brackets=brackets,
            symbols=self.symbols,
            snapshot_ms=observed_ms,
            source_origin=source_origin,
            term_basis=term_basis,
        )
        for sym in self.symbols:
            if sym not in snapshot.filters:
                raise FilterResolutionError(f"MISSING_SYMBOL_FILTER:{sym}")

        if self.snapshot_path is not None:
            sha = save_venue_rules_snapshot(snapshot, self.snapshot_path)
        else:
            sha = canonical_sha256(snapshot.as_dict())
        self._observed_ms = observed_ms
        self._snapshot = snapshot
        self._snapshot_sha256 = sha
        return snapshot

    def load_sealed_snapshot(
        self,
        path: Path,
        *,
        observed_ms: int | None = None,
    ) -> VenueRulesSnapshot:
        snapshot = load_venue_rules_snapshot(Path(path))
        for sym in self.symbols:
            if sym not in snapshot.filters:
                raise FilterResolutionError(f"MISSING_SYMBOL_FILTER:{sym}")
        self._observed_ms = (
            snapshot.snapshot_ms
            if observed_ms is None
            else require_exact_int(observed_ms, "observed_ms", minimum=1)
        )
        self._snapshot = snapshot
        self._snapshot_sha256 = canonical_sha256(snapshot.as_dict())
        return snapshot

    def _is_fresh(self, ts_ms: int) -> bool:
        return (
            self._observed_ms is not None
            and self._snapshot is not None
            and 0 <= ts_ms - self._observed_ms < self.ttl_ms
        )

    def resolve_filter(self, symbol: str, ts_ms: int) -> EffectiveFilterSpec | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return self._snapshot.filters.get(symbol)

    def resolve_margin_brackets(self, symbol: str, ts_ms: int) -> SymbolMarginBracketSpec | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return self._snapshot.margin_brackets.get(symbol)

    def filter_specs_map(self, ts_ms: int) -> dict[str, dict[str, Decimal]]:
        if not self._is_fresh(ts_ms):
            return {}
        assert self._snapshot is not None
        out: dict[str, dict[str, Decimal]] = {}
        for sym in self.symbols:
            spec = self._snapshot.filters.get(sym)
            if spec is not None:
                out[sym] = {
                    "tick_size": spec.tick_size,
                    "lot_step": spec.lot_step,
                    "min_qty": spec.min_qty,
                    "max_qty": spec.max_qty,
                    "min_notional": spec.min_notional,
                }
        return out

    def context_metadata(self, ts_ms: int) -> dict[str, Any] | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return {
            "schema_version": self._snapshot.schema_version,
            "snapshot_ms": self._snapshot.snapshot_ms,
            "snapshot_sha256": self._snapshot_sha256,
            "source_origin": self._snapshot.source_origin,
            "term_basis": self._snapshot.term_basis.value,
            "filter_symbols": sorted(self._snapshot.filters),
            "margin_bracket_symbols": sorted(self._snapshot.margin_brackets),
        }
