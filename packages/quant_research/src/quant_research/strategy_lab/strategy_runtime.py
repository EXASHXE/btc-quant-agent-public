"""S9 multi-strategy runtime: shared immutable inputs, clocks, drain/switch/rollback, and shadow isolation.

S9-D guarantees:
- One immutable SharedMarketGeneration acquired ONCE per cycle for all independent
  consumers (read-only existing RollingCache/snapshot or injected offline fixture).
- Explicitly claims ZERO network savings (acquisition deduplicates in-memory reads
  for identical cycle windows; extra frames/retention/symbols still cost fetches).
- NEVER modifies RollingCache retention (RETENTION_OPENS untouched) and NEVER
  fabricates fictitious/partial weekly bars.
- Per-strategy independent UTC clocks & warmups; fail closed on missing weekly,
  OI, OI unit certificate, funding, frame, or bar gap.
- Cycle-boundary A->B switch: old A enters DRAIN_ONLY preserving exact originating
  (strategy_id, version, spec_sha256, code_sha256), opens zero new episodes,
  processes terminal updates (INVALID/EXPIRED); B runs on non-conflicting symbols
  and defers on conflicting eligible symbols under EXCLUSIVE_PER_SYMBOL.
- Signal episode lifecycle is explicitly separated from manual exchange positions
  (account_context_status=UNAVAILABLE).
- Rollback restores previous selection at next cycle boundary without DB downgrade.
- Shadow exceptions NEVER block or alter B2/eligible execution; synthetic shadow
  cards NEVER enter legacy decision.sqlite, production_card_ids, Feishu, or overlays.
"""

from __future__ import annotations

import hmac
import os
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

from quant_core.admission import CausalAdapter
from quant_core.certified_oi import OiCertificationPolicy
from quant_core.engine_v1 import MarketSnapshotAdapter
from quant_core.journal import Journal
from quant_core.market_context import FundingPoint, OiPoint
from quant_core.model import DEFAULT_POLICY, DecisionError, Market
from quant_core.model import digest as b2_digest
from quant_core.oi_publication import OiPublicationReference
from quant_core.plan_manifest import WARM_BARS
from quant_core.reader import CoreJournalReader
from quant_core.rolling_cache import FRAMES_MS as CACHE_FRAMES_MS
from quant_core.rolling_cache import RETENTION_OPENS, RollingCache
from quant_core.runtime_state import private_state, scan_lock
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC, LegacyB2Adapter
from quant_core.strategy_contracts import (
    ACTIVE_EPISODE_STATES,
    ALLOWED_RAW_FRAME_SET,
    DAY_MS,
    EPISODE_DOMAIN_DISCLAIMER,
    FRAME_WIDTH_MS,
    SHA256_RE,
    WEEK_EPOCH_OFFSET_MS,
    WEEK_MS,
    DerivedBar,
    HorizonCandidateV1,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategyIdentity,
    StrategySpec,
    canonical_sha256,
    freeze_value,
    require_contract,
    require_exact_int,
    require_sha256,
    require_symbol,
)
from quant_transport.routes import SourceBlocked

from .multi_horizon_strategies import SWING_MEDIUM_SPEC, intraday_candidate, swing_candidate
from .regime_router import NO_ELIGIBLE_STRATEGY, SHADOW_STRATEGY_IDS, SQUEEZE_OI_SHADOW_V1
from .regime_router_v2 import RegimeRouterV2
from .strategy_catalog import DEFAULT_STRATEGY_CATALOG, CatalogEntry, StrategyCatalog
from .strategy_journal_v2 import (
    DEDUP_SCOPE_IN_PROCESS,
    FORBIDDEN_PATH_COMPONENTS,
    TERMINAL_COMPLETED_CYCLE_STATUSES,
    CycleReceiptReaderV2,
    CycleReceiptStoreV2,
    JournalV2Error,
    StrategyJournalV2,
    StrategyJournalV2Reader,
    compute_cycle_logical_publication_id,
    cycle_receipt_store_path,
    strategy_journal_path,
)
from .strategy_selection import (
    ActiveSelectionSnapshot,
    CycleBoundaryIdentity,
    FinalPublicationApprovalVerdict,
    MidCycleGuardVerdict,
    RecoveryIdentity,
    SelectionError,
    SelectionManager,
    SelectionSlot,
    build_cycle_boundary_identity,
    build_recovery_identity,
    cycle_boundary_from_dict,
    recovery_identity_from_dict,
    verify_recovery_identity_match,
)


class RuntimeExecutionError(StrategyContractError):
    """Typed fail-closed error raised by S9 runtime orchestration."""


LEGACY_RECOVERY_BASELINE_SCHEMA = "S9_LEGACY_RECOVERY_BASELINE_V1"


def _legacy_step_key(lane: str, strategy_id: str, strategy_version: str, symbol: str) -> str:
    return f"{lane}:{strategy_id}@{strategy_version}:{symbol}"


def _bar_close_ms(bar: Any) -> int:
    val = getattr(bar, "close_ms", getattr(bar, "end_ms", None))
    return require_exact_int(val, "bar.close_ms", minimum=1)


def _bar_open_ms(bar: Any) -> int:
    return require_exact_int(getattr(bar, "open_ms", None), "bar.open_ms", minimum=0)


def _bar_available_ms(bar: Any) -> int:
    if hasattr(bar, "available_ms"):
        return require_exact_int(bar.available_ms, "bar.available_ms", minimum=1)
    src = getattr(bar, "source", None)
    if isinstance(src, Mapping) and "source_available_venue_ms" in src:
        return require_exact_int(src["source_available_venue_ms"], "bar.available_ms", minimum=1)
    return _bar_close_ms(bar)


def _bar_digest(bar: Any, symbol: str, frame: str) -> str:
    src = getattr(bar, "source", None)
    if isinstance(src, Mapping) and type(src.get("source_row_sha256")) is str:
        raw_sha = src["source_row_sha256"]
        if SHA256_RE.fullmatch(raw_sha):
            return raw_sha
    if type(getattr(bar, "row_sha", None)) is str and SHA256_RE.fullmatch(bar.row_sha):
        return bar.row_sha
    return canonical_sha256(
        {
            "symbol": symbol,
            "frame": frame,
            "open_ms": _bar_open_ms(bar),
            "close_ms": _bar_close_ms(bar),
            "available_ms": _bar_available_ms(bar),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
        }
    )


def _validate_bar_fields(bar: Any, symbol: str, frame: str) -> None:
    b_sym = getattr(bar, "symbol", symbol)
    b_frame = getattr(bar, "frame", frame)
    require_contract(b_sym == symbol and b_frame == frame, "INVALID_BAR_IDENTITY", f"{symbol}:{frame}")
    open_ms = _bar_open_ms(bar)
    close_ms = _bar_close_ms(bar)
    avail_ms = _bar_available_ms(bar)
    width = FRAME_WIDTH_MS[frame]
    require_contract(
        open_ms % width == 0 and close_ms == open_ms + width and avail_ms >= close_ms,
        "INVALID_BAR_ALIGNMENT",
        f"{symbol}:{frame}:{open_ms}",
    )
    for attr in ("open", "high", "low", "close", "volume"):
        val = getattr(bar, attr, None)
        require_contract(isinstance(val, Decimal) and val.is_finite(), "INVALID_BAR_DECIMAL", attr)
    require_contract(
        Decimal(0) < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
        and bar.volume >= Decimal(0),
        "INVALID_BAR_OHLCV",
        f"{symbol}:{frame}:{open_ms}",
    )


@dataclass(frozen=True, slots=True)
class SymbolMarketSnapshot:
    """Immutable per-symbol market snapshot inside one SharedMarketGeneration."""

    symbol: str
    bars: Mapping[str, tuple[Any, ...]]
    funding: tuple[FundingPoint, ...] = ()
    oi: tuple[OiPoint, ...] = ()
    context: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    legacy_market: Market | None = None
    certified_oi: OiPublicationReference | None = None

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_contract(isinstance(self.bars, Mapping), "INVALID_BARS_MAPPING")
        frozen_bars: dict[str, tuple[Any, ...]] = {}
        for frame, seq in sorted(self.bars.items()):
            require_contract(type(frame) is str and frame in ALLOWED_RAW_FRAME_SET, "INVALID_RAW_FRAME", repr(frame))
            require_contract(isinstance(seq, tuple), "BARS_MUST_BE_TUPLE", frame)
            frozen_bars[frame] = seq
        object.__setattr__(self, "bars", MappingProxyType(frozen_bars))
        require_contract(isinstance(self.funding, tuple), "FUNDING_MUST_BE_TUPLE")
        require_contract(isinstance(self.oi, tuple), "OI_MUST_BE_TUPLE")
        require_contract(isinstance(self.context, Mapping), "INVALID_CONTEXT_MAPPING")
        object.__setattr__(self, "context", freeze_value(self.context))
        if self.legacy_market is not None:
            require_contract(
                isinstance(self.legacy_market, Market) and self.legacy_market.symbol == self.symbol,
                "INVALID_LEGACY_MARKET_SNAPSHOT",
                self.symbol,
            )


@dataclass(frozen=True, slots=True)
class SharedMarketGeneration:
    """Single immutable per-cycle market input generation shared read-only across all strategies."""

    generation_id: str
    cycle_ms: int
    bar_cutoff_ms: int
    evidence_lane: str
    source_origin: str
    source_publication_sha256: str
    symbols: Mapping[str, SymbolMarketSnapshot]
    source_kind: str
    acquisition_calls: int = 1
    network_savings_claimed: bool = False
    rolling_cache_retention_unchanged: bool = True

    def __post_init__(self) -> None:
        require_sha256(self.generation_id, "generation_id")
        require_exact_int(self.cycle_ms, "cycle_ms", minimum=1)
        require_exact_int(self.bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
        require_contract(self.bar_cutoff_ms <= self.cycle_ms, "FUTURE_BAR_CUTOFF")
        require_sha256(self.source_publication_sha256, "source_publication_sha256")
        require_contract(self.acquisition_calls == 1, "INVALID_ACQUISITION_COUNT")
        require_contract(self.network_savings_claimed is False, "NETWORK_SAVINGS_CLAIM_FORBIDDEN")
        require_contract(self.rolling_cache_retention_unchanged is True, "RETENTION_MUTATION_FORBIDDEN")
        require_contract(isinstance(self.symbols, Mapping), "INVALID_SYMBOLS_MAPPING")
        object.__setattr__(
            self,
            "symbols",
            MappingProxyType({sym: self.symbols[sym] for sym in sorted(self.symbols)}),
        )


def _strip_future_symbol_snapshot(
    snap: SymbolMarketSnapshot,
    *,
    bar_cutoff_ms: int,
    cycle_ms: int,
) -> SymbolMarketSnapshot:
    """Enforce strict causality at generation boundary: discard any forming/future observations."""
    causal_bars: dict[str, tuple[Any, ...]] = {}
    for frame, seq in sorted(snap.bars.items()):
        kept = []
        for bar in seq:
            c_ms = _bar_close_ms(bar)
            a_ms = _bar_available_ms(bar)
            if c_ms <= bar_cutoff_ms and a_ms <= cycle_ms:
                kept.append(bar)
        kept.sort(key=_bar_open_ms)
        causal_bars[frame] = tuple(kept)

    causal_funding = tuple(
        sorted(
            (p for p in snap.funding if p.event_ms <= cycle_ms and p.available_ms <= cycle_ms),
            key=lambda p: (p.event_ms, p.available_ms),
        )
    )
    causal_oi = tuple(
        sorted(
            (p for p in snap.oi if p.event_ms <= cycle_ms and p.available_ms <= cycle_ms),
            key=lambda p: (p.event_ms, p.available_ms),
        )
    )
    legacy_market = snap.legacy_market
    if legacy_market is not None:
        require_contract(
            legacy_market.cutoff_ms <= bar_cutoff_ms and legacy_market.evaluated_ms <= cycle_ms,
            "FUTURE_LEGACY_MARKET",
            snap.symbol,
        )
    return SymbolMarketSnapshot(
        symbol=snap.symbol,
        bars=causal_bars,
        funding=causal_funding,
        oi=causal_oi,
        context=snap.context,
        legacy_market=replace(legacy_market, bars={
            frame: bars[-WARM_BARS:] for frame, bars in legacy_market.bars.items()
        }) if legacy_market is not None else None,
        certified_oi=snap.certified_oi,
    )


def build_shared_generation(
    *,
    cycle_ms: int,
    bar_cutoff_ms: int,
    evidence_lane: str,
    source_origin: str,
    source_publication_sha256: str,
    symbol_snapshots: Mapping[str, SymbolMarketSnapshot],
    source_kind: str,
) -> SharedMarketGeneration:
    """Build one causally-filtered, immutable SharedMarketGeneration with deterministic digest."""
    require_exact_int(cycle_ms, "cycle_ms", minimum=1)
    require_exact_int(bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
    require_contract(bar_cutoff_ms <= cycle_ms, "FUTURE_BAR_CUTOFF")
    require_sha256(source_publication_sha256, "source_publication_sha256")

    clean_snaps: dict[str, SymbolMarketSnapshot] = {}
    digest_body: dict[str, Any] = {
        "cycle_ms": cycle_ms,
        "bar_cutoff_ms": bar_cutoff_ms,
        "evidence_lane": evidence_lane,
        "source_origin": source_origin,
        "source_publication_sha256": source_publication_sha256,
        "symbols": {},
    }
    for sym in sorted(symbol_snapshots):
        require_symbol(sym)
        snap = symbol_snapshots[sym]
        require_contract(snap.symbol == sym, "SYMBOL_SNAPSHOT_KEY_MISMATCH", sym)
        causal = _strip_future_symbol_snapshot(snap, bar_cutoff_ms=bar_cutoff_ms, cycle_ms=cycle_ms)
        clean_snaps[sym] = causal
        digest_body["symbols"][sym] = {
            "bars": {
                frame: [_bar_digest(bar, sym, frame) for bar in seq]
                for frame, seq in sorted(causal.bars.items())
            },
            "funding": [
                {
                    "event_ms": p.event_ms,
                    "available_ms": p.available_ms,
                    "rate": p.rate,
                }
                for p in causal.funding
            ],
            "oi": [
                {
                    "event_ms": p.event_ms,
                    "available_ms": p.available_ms,
                    "quantity": p.quantity,
                    "unit": p.unit,
                    "unit_evidence_sha": p.unit_evidence_sha,
                    "unit_available_ms": p.unit_available_ms,
                }
                for p in causal.oi
            ],
            "context": causal.context,
        }
        if causal.certified_oi is not None:
            ref = causal.certified_oi
            digest_body["symbols"][sym]["certified_oi"] = {
                "publication_sha256": ref.publication_sha256, "scan": ref.scan, "policy_sha256": ref.trust.sha256,
            }

    return SharedMarketGeneration(
        generation_id=canonical_sha256(digest_body),
        cycle_ms=cycle_ms,
        bar_cutoff_ms=bar_cutoff_ms,
        evidence_lane=evidence_lane,
        source_origin=source_origin,
        source_publication_sha256=source_publication_sha256,
        symbols=clean_snaps,
        source_kind=source_kind,
        acquisition_calls=1,
        network_savings_claimed=False,
        rolling_cache_retention_unchanged=True,
    )


class SharedInputProvider(Protocol):
    """Acquires one SharedMarketGeneration once per cycle for all strategy consumers."""

    @property
    def acquisition_count(self) -> int: ...

    def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration: ...


class SharedGenerationSnapshotAdapter(MarketSnapshotAdapter):
    """Read-only MarketSnapshotAdapter serving frozen B2 directly from one SharedMarketGeneration.

    Performs zero SQLite, file, or network I/O and guarantees B2 consumes the exact
    single-acquisition SharedMarketGeneration shared with all other cycle consumers.
    """

    def __init__(self, generation: SharedMarketGeneration) -> None:
        require_contract(isinstance(generation, SharedMarketGeneration), "INVALID_SHARED_GENERATION")
        self._generation = generation
        self._read_count = 0

    @property
    def generation(self) -> SharedMarketGeneration:
        return self._generation

    @property
    def read_count(self) -> int:
        return self._read_count

    def read(
        self,
        symbol: str,
        *,
        scan: int | None = None,
        as_of_ms: int | None = None,
    ) -> Market:
        snap = self._generation.symbols.get(symbol)
        if snap is None:
            raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF", symbol)
        market = snap.legacy_market
        if market is None:
            raise DecisionError("SHARED_GENERATION_LEGACY_MARKET_MISSING", symbol)
        if scan is not None and market.source.get("source_scan_id") != scan:
            raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF", f"scan={scan}")
        if as_of_ms is not None and market.evaluated_ms > as_of_ms:
            raise DecisionError("LATE_SOURCE_PUBLICATION", f"{market.evaluated_ms}>{as_of_ms}")
        if (
            market.cutoff_ms != self._generation.bar_cutoff_ms
            or market.source.get("source_publication_sha256") != self._generation.source_publication_sha256
        ):
            raise DecisionError("SHARED_GENERATION_BINDING_MISMATCH", symbol)
        self._read_count += 1
        return market

    def rejected_reference(self, *, scan: int | None, as_of_ms: int | None) -> dict[str, Any] | None:
        return None


class CausalAdapterInputProvider:
    """Acquires one SharedMarketGeneration per cycle from a read-only CausalAdapter / MarketSnapshotAdapter.

    Reads each symbol ONCE per cycle during acquire() and populates both the
    normalized bars/funding/oi/context (for V2/shadow strategies) and legacy_market
    (for B2 via SharedGenerationSnapshotAdapter).
    """

    def __init__(
        self,
        *,
        evidence_db: Path | None = None,
        adapter: MarketSnapshotAdapter | None = None,
        lineage_origin: str | None = None,
        scan_resolver: Callable[[int], int | None] | None = None,
        oi_policy: OiCertificationPolicy | None = None,
    ) -> None:
        if adapter is None:
            require_contract(evidence_db is not None, "EVIDENCE_DB_OR_ADAPTER_REQUIRED")
            assert evidence_db is not None
            adapter = CausalAdapter(evidence_db, lineage_origin=lineage_origin)
        self._adapter = adapter
        self._oi_policy = oi_policy
        self._scan_resolver = scan_resolver
        self._acquisition_count = 0
        self._underlying_read_count = 0

    @property
    def acquisition_count(self) -> int:
        return self._acquisition_count

    @property
    def underlying_read_count(self) -> int:
        """Count symbol views consumed, including those read in one batch."""
        return self._underlying_read_count

    def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
        require_exact_int(cycle_ms, "cycle_ms", minimum=1)
        require_contract(len(symbols) > 0, "SYMBOLS_REQUIRED")
        self._acquisition_count += 1
        scan = self._scan_resolver(cycle_ms) if self._scan_resolver is not None else None

        snaps: dict[str, SymbolMarketSnapshot] = {}
        bar_cutoff_ms: int | None = None
        evidence_lane: str | None = None
        source_origin: str | None = None
        pub_sha: str | None = None

        universe = tuple(sorted(set(symbols)))
        for sym in universe:
            require_symbol(sym)
        as_of_ms = None if scan is not None else cycle_ms
        batch = None
        # Custom adapters (including subclasses) retain their single-read dispatch.
        if type(self._adapter) is CausalAdapter and scan is not None and len(universe) > 1:
            batch = self._adapter.read_views_batch(universe, scan=scan, as_of_ms=as_of_ms)

        for sym in universe:
            if batch is not None:
                market, legacy_market = batch[sym]
            elif isinstance(self._adapter, CausalAdapter):
                market, legacy_market = self._adapter.read_views(sym, scan=scan, as_of_ms=as_of_ms)
            else:
                market = legacy_market = self._adapter.read(sym, scan=scan, as_of_ms=as_of_ms)
            self._underlying_read_count += 1
            require_contract(
                market.evaluated_ms <= cycle_ms,
                "FUTURE_MARKET_PUBLICATION",
                f"{sym}: evaluated_ms={market.evaluated_ms} > cycle_ms={cycle_ms}",
            )
            m_lane = str(market.source.get("source_lane", "SYNTHETIC_QA_ONLY"))
            m_origin = str(market.source.get("source_origin", "OFFLINE_FIXTURE_V2"))
            m_pub_sha = require_sha256(
                market.source.get("source_publication_sha256"), "source_publication_sha256"
            )
            if bar_cutoff_ms is None:
                bar_cutoff_ms = market.cutoff_ms
                evidence_lane = m_lane
                source_origin = m_origin
                pub_sha = m_pub_sha
            else:
                require_contract(
                    market.cutoff_ms == bar_cutoff_ms
                    and m_lane == evidence_lane
                    and m_origin == source_origin
                    and m_pub_sha == pub_sha,
                    "MIXED_PUBLICATION_GENERATION",
                    sym,
                )

            funding_rows = (
                (market.context.get("funding") or {}).get("values", {}).get("rows", ())
                if isinstance(market.context, Mapping)
                else ()
            )
            funding_pts: list[FundingPoint] = []
            for row in funding_rows:
                if isinstance(row, Mapping) and "source_ms" in row and "fundingRate" in row:
                    ev_ms = int(row["source_ms"])
                    rate_val = row["fundingRate"]
                    rate = rate_val if isinstance(rate_val, Decimal) else Decimal(str(rate_val))
                    funding_pts.append(
                        FundingPoint(
                            symbol=sym,
                            event_ms=ev_ms,
                            available_ms=max(ev_ms, market.evaluated_ms),
                            receipt_ms=None,
                            rate=rate,
                        )
                    )

            oi_vals = (
                (market.context.get("oi") or {}).get("values", {})
                if isinstance(market.context, Mapping)
                else {}
            )
            oi_pts: list[OiPoint] = []
            if isinstance(oi_vals, Mapping) and "openInterest" in oi_vals:
                oi_ev = int(oi_vals.get("time", market.cutoff_ms))
                qty_raw = oi_vals["openInterest"]
                qty = qty_raw if isinstance(qty_raw, Decimal) else Decimal(str(qty_raw))
                oi_pts.append(
                    OiPoint(
                        symbol=sym,
                        event_ms=oi_ev,
                        available_ms=max(oi_ev, market.evaluated_ms),
                        receipt_ms=None,
                        quantity=qty,
                        notional=None,
                        unit="UNKNOWN",
                        base_asset=sym.removesuffix("USDT"),
                        base_per_contract=None,
                        unit_evidence_sha=None,
                        unit_available_ms=None,
                    )
                )

            certified_oi = None
            if self._oi_policy is not None and isinstance(self._adapter, CausalAdapter):
                certified_oi = OiPublicationReference(
                    self._adapter.path, market.source["source_scan_id"], m_pub_sha, self._oi_policy,
                )
            snaps[sym] = SymbolMarketSnapshot(
                symbol=sym,
                bars=dict(market.bars),
                funding=tuple(funding_pts),
                oi=tuple(oi_pts),
                context=market.context,
                legacy_market=legacy_market,
                certified_oi=certified_oi,
            )

        assert bar_cutoff_ms is not None and evidence_lane is not None
        assert source_origin is not None and pub_sha is not None
        return build_shared_generation(
            cycle_ms=cycle_ms,
            bar_cutoff_ms=bar_cutoff_ms,
            evidence_lane=evidence_lane,
            source_origin=source_origin,
            source_publication_sha256=pub_sha,
            symbol_snapshots=snaps,
            source_kind="CAUSAL_ADAPTER_READONLY",
        )


class FixtureInputProvider:
    """Offline synthetic SharedInputProvider recording exact single-acquisition counts."""

    def __init__(
        self,
        loader: Callable[[int, tuple[str, ...]], SharedMarketGeneration],
    ) -> None:
        self._loader = loader
        self._acquisition_count = 0
        self._history: list[tuple[int, tuple[str, ...], str]] = []

    @property
    def acquisition_count(self) -> int:
        return self._acquisition_count

    @property
    def history(self) -> tuple[tuple[int, tuple[str, ...], str], ...]:
        return tuple(self._history)

    def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
        self._acquisition_count += 1
        generation = self._loader(cycle_ms, symbols)
        require_contract(isinstance(generation, SharedMarketGeneration), "INVALID_SHARED_GENERATION")
        require_contract(generation.cycle_ms == cycle_ms, "GENERATION_CYCLE_MISMATCH")
        self._history.append((cycle_ms, symbols, generation.generation_id))
        return generation


class RollingCacheInputProvider:
    """Strict read-only consumer of an existing validated RollingCache.

    Opens RollingCache(create=False), reads bars inside one snapshot() transaction
    per cycle without ever writing, ingesting, resolving, or changing RETENTION_OPENS.
    """

    def __init__(
        self,
        *,
        cache_root: Path,
        namespace: str,
        evidence_lane: str,
        source_origin: str,
        source_publication_sha256: str,
        bar_cutoff_resolver: Callable[[int], int] | None = None,
        funding_by_symbol: Mapping[str, tuple[FundingPoint, ...]] | None = None,
        oi_by_symbol: Mapping[str, tuple[OiPoint, ...]] | None = None,
        context_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        # Read-only open only (create=False).
        self._cache = RollingCache(cache_root, namespace, create=False)
        self._evidence_lane = evidence_lane
        self._source_origin = source_origin
        self._pub_sha = require_sha256(source_publication_sha256, "source_publication_sha256")
        self._bar_cutoff_resolver = bar_cutoff_resolver
        self._funding_by_symbol = funding_by_symbol or {}
        self._oi_by_symbol = oi_by_symbol or {}
        self._context_by_symbol = context_by_symbol or {}
        self._acquisition_count = 0
        self._last_cache_generation: int | None = None

    @property
    def acquisition_count(self) -> int:
        return self._acquisition_count

    @property
    def last_cache_generation(self) -> int | None:
        return self._last_cache_generation

    def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
        self._acquisition_count += 1
        cutoff_ms = self._bar_cutoff_resolver(cycle_ms) if self._bar_cutoff_resolver else cycle_ms
        snaps: dict[str, SymbolMarketSnapshot] = {}
        with self._cache.snapshot() as reader:
            for sym in sorted(set(symbols)):
                require_symbol(sym)
                bars_by_frame: dict[str, tuple[Any, ...]] = {}
                for frame, width in CACHE_FRAMES_MS.items():
                    end_ms = (cutoff_ms // width) * width
                    count = RETENTION_OPENS[frame]
                    if end_ms >= width:
                        probe = reader.window(sym, frame, end_ms=end_ms, count=count, as_of_ms=cycle_ms)
                        self._last_cache_generation = probe.generation
                        if probe.status == "OK":
                            bars_by_frame[frame] = probe.bars
                        elif probe.status == "WARMUP" and probe.observed > 0:
                            # Read exact contiguous suffix without changing RollingCache retention.
                            suffix = reader.window(
                                sym, frame, end_ms=end_ms, count=probe.observed, as_of_ms=cycle_ms
                            )
                            bars_by_frame[frame] = suffix.bars if suffix.status == "OK" else ()
                        else:
                            bars_by_frame[frame] = ()
                    else:
                        bars_by_frame[frame] = ()
                snaps[sym] = SymbolMarketSnapshot(
                    symbol=sym,
                    bars=bars_by_frame,
                    funding=tuple(self._funding_by_symbol.get(sym, ())),
                    oi=tuple(self._oi_by_symbol.get(sym, ())),
                    context=dict(self._context_by_symbol.get(sym, {})),
                )
        return build_shared_generation(
            cycle_ms=cycle_ms,
            bar_cutoff_ms=cutoff_ms,
            evidence_lane=self._evidence_lane,
            source_origin=self._source_origin,
            source_publication_sha256=self._pub_sha,
            symbol_snapshots=snaps,
            source_kind="ROLLING_CACHE_READONLY",
        )


def derive_closed_weekly_bars(
    daily_bars: Sequence[Any],
    *,
    symbol: str,
    bar_cutoff_ms: int,
    cycle_ms: int,
    required_weeks: int,
) -> tuple[DerivedBar, ...]:
    """Derive strictly closed, contiguous ISO-UTC 1w bars from complete 7-day 1d sets.

    NEVER emits a partial/forming week and NEVER fabricates a fictitious week.
    Raises RuntimeExecutionError("WEEKLY_INCOMPLETE_OR_INSUFFICIENT") on any missing day
    or insufficient closed weeks.
    """
    require_symbol(symbol)
    require_exact_int(bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
    require_exact_int(cycle_ms, "cycle_ms", minimum=1)
    require_exact_int(required_weeks, "required_weeks", minimum=1)

    by_week: dict[int, dict[int, Any]] = {}
    for bar in daily_bars:
        _validate_bar_fields(bar, symbol, "1d")
        open_ms = _bar_open_ms(bar)
        close_ms = _bar_close_ms(bar)
        avail_ms = _bar_available_ms(bar)
        if close_ms > bar_cutoff_ms or avail_ms > cycle_ms:
            continue
        week_open = ((open_ms - WEEK_EPOCH_OFFSET_MS) // WEEK_MS) * WEEK_MS + WEEK_EPOCH_OFFSET_MS
        week_close = week_open + WEEK_MS
        if week_close > bar_cutoff_ms:
            # In-progress week is strictly excluded (never fabricate partial week).
            continue
        bucket = by_week.setdefault(week_open, {})
        if open_ms in bucket:
            raise RuntimeExecutionError("FRAME_DATA_GAP", f"duplicate 1d open_ms={open_ms}")
        bucket[open_ms] = bar

    derived: list[DerivedBar] = []
    for week_open in sorted(by_week):
        bucket = by_week[week_open]
        expected_days = tuple(week_open + k * DAY_MS for k in range(7))
        if set(bucket.keys()) != set(expected_days):
            # Incomplete week cannot be emitted; keep checking whether later contiguous complete weeks satisfy warmup.
            continue
        days = [bucket[d] for d in expected_days]
        derived.append(
            DerivedBar(
                symbol=symbol,
                frame="1w",
                open_ms=week_open,
                close_ms=week_open + WEEK_MS,
                available_ms=max(_bar_available_ms(d) for d in days),
                open=days[0].open,
                high=max(d.high for d in days),
                low=min(d.low for d in days),
                close=days[-1].close,
                volume=sum((d.volume for d in days), Decimal(0)),
                source_bar_open_ms=expected_days,
                source_bar_shas=tuple(_bar_digest(d, symbol, "1d") for d in days),
            )
        )

    if len(derived) < required_weeks:
        raise RuntimeExecutionError(
            "WEEKLY_INCOMPLETE_OR_INSUFFICIENT",
            f"{symbol}: closed_weeks={len(derived)} < required={required_weeks}",
        )

    # Ensure the latest required_weeks closed weeks end at the latest closed week boundary and have zero gaps.
    latest_closed_week_end = (
        ((bar_cutoff_ms - WEEK_EPOCH_OFFSET_MS) // WEEK_MS) * WEEK_MS + WEEK_EPOCH_OFFSET_MS
    )
    tail = derived[-required_weeks:]
    if tail[-1].close_ms != latest_closed_week_end:
        raise RuntimeExecutionError(
            "WEEKLY_INCOMPLETE_OR_INSUFFICIENT",
            f"{symbol}: latest closed week {tail[-1].close_ms} != expected {latest_closed_week_end}",
        )
    for idx in range(1, len(tail)):
        if tail[idx].open_ms != tail[idx - 1].open_ms + WEEK_MS:
            raise RuntimeExecutionError(
                "WEEKLY_INCOMPLETE_OR_INSUFFICIENT",
                f"{symbol}: weekly gap between {tail[idx - 1].open_ms} and {tail[idx].open_ms}",
            )
    return tuple(tail)


def _validate_raw_frame_tail(
    bars: Sequence[Any],
    *,
    symbol: str,
    frame: str,
    bar_cutoff_ms: int,
    cycle_ms: int,
    warmup: int,
) -> tuple[Any, ...]:
    width = FRAME_WIDTH_MS[frame]
    causal: list[Any] = []
    seen_opens: set[int] = set()
    for bar in bars:
        _validate_bar_fields(bar, symbol, frame)
        open_ms = _bar_open_ms(bar)
        close_ms = _bar_close_ms(bar)
        avail_ms = _bar_available_ms(bar)
        if close_ms > bar_cutoff_ms or avail_ms > cycle_ms:
            continue
        if open_ms in seen_opens:
            raise RuntimeExecutionError("FRAME_DATA_GAP", f"{symbol}:{frame} duplicate open_ms={open_ms}")
        seen_opens.add(open_ms)
        causal.append(bar)
    causal.sort(key=_bar_open_ms)
    if len(causal) < warmup:
        raise RuntimeExecutionError(
            "WARMUP_INSUFFICIENT",
            f"{symbol}:{frame} observed={len(causal)} < warmup={warmup}",
        )
    tail = causal[-warmup:]
    expected_latest_close = (bar_cutoff_ms // width) * width
    if _bar_close_ms(tail[-1]) != expected_latest_close:
        raise RuntimeExecutionError(
            "FRAME_DATA_GAP",
            f"{symbol}:{frame} latest_close={_bar_close_ms(tail[-1])} != expected={expected_latest_close}",
        )
    for idx in range(1, len(tail)):
        if _bar_open_ms(tail[idx]) != _bar_open_ms(tail[idx - 1]) + width:
            raise RuntimeExecutionError(
                "FRAME_DATA_GAP",
                f"{symbol}:{frame} gap between {_bar_open_ms(tail[idx - 1])} and {_bar_open_ms(tail[idx])}",
            )
    return tuple(causal)


def slice_for_strategy(
    generation: SharedMarketGeneration,
    spec: StrategySpec,
    symbol: str,
    *,
    prior_card: Mapping[str, Any] | None = None,
    drain_only: bool = False,
) -> tuple[StrategyEvaluationInput | None, str | None]:
    """Build one causally validated immutable StrategyEvaluationInput or return a fail-closed reason."""
    reqs = spec.data_requirements
    if not reqs.accepts_decision_time(generation.cycle_ms):
        return None, "SKIPPED_OFF_SCHEDULE"

    snap = generation.symbols.get(symbol)
    if snap is None:
        return None, "MISSING_SYMBOL"

    validated_bars: dict[str, tuple[Any, ...]] = {}
    try:
        for frame in reqs.raw_frames:
            raw_seq = snap.bars.get(frame)
            if spec.strategy_id == SQUEEZE_OI_SHADOW_V1 and frame == "5m":
                validated_bars[frame] = raw_seq or ()
                continue
            if raw_seq is None or len(raw_seq) == 0:
                return None, f"MISSING_FRAME:{frame}"
            validated_bars[frame] = _validate_raw_frame_tail(
                raw_seq,
                symbol=symbol,
                frame=frame,
                bar_cutoff_ms=generation.bar_cutoff_ms,
                cycle_ms=generation.cycle_ms,
                warmup=reqs.warmup_bars[frame],
            )
            if spec.strategy_id == B2_STRATEGY_SPEC.strategy_id:
                validated_bars[frame] = validated_bars[frame][-WARM_BARS:]

        for dframe in reqs.derived_frames:
            if dframe == "1w":
                validated_bars["1w"] = derive_closed_weekly_bars(
                    validated_bars["1d"],
                    symbol=symbol,
                    bar_cutoff_ms=generation.bar_cutoff_ms,
                    cycle_ms=generation.cycle_ms,
                    required_weeks=reqs.warmup_bars["1w"],
                )
            else:
                return None, f"UNSUPPORTED_DERIVED_FRAME:{dframe}"
    except StrategyContractError as exc:
        return None, exc.code

    causal_funding = tuple(
        p
        for p in snap.funding
        if p.symbol == symbol
        and p.event_ms <= generation.cycle_ms
        and p.available_ms <= generation.cycle_ms
        and isinstance(p.rate, Decimal)
        and p.rate.is_finite()
    )
    if reqs.requires_funding and len(causal_funding) < reqs.min_funding_points:
        return None, "FUNDING_MISSING_OR_INSUFFICIENT"

    causal_oi = tuple(
        p
        for p in snap.oi
        if p.symbol == symbol
        and p.event_ms <= generation.cycle_ms
        and p.available_ms <= generation.cycle_ms
        and p.quantity is not None
        and isinstance(p.quantity, Decimal)
        and p.quantity.is_finite()
        and p.quantity > Decimal(0)
    )
    if reqs.requires_oi:
        if len(causal_oi) < reqs.min_oi_points:
            return None, "OI_MISSING_OR_INSUFFICIENT"
        if reqs.requires_oi_unit_cert:
            certified = [
                p
                for p in causal_oi
                if p.unit in {"BASE", "CONTRACT"}
                and type(p.unit_evidence_sha) is str
                and SHA256_RE.fullmatch(p.unit_evidence_sha) is not None
                and type(p.unit_available_ms) is int
                and p.unit_available_ms <= generation.cycle_ms
                and (
                    p.unit == "BASE"
                    or (
                        p.base_per_contract is not None
                        and isinstance(p.base_per_contract, Decimal)
                        and p.base_per_contract.is_finite()
                        and p.base_per_contract > Decimal(0)
                    )
                )
            ]
            if len(certified) < reqs.min_oi_points:
                return None, "OI_UNIT_CERT_MISSING"
            causal_oi = tuple(certified)

    if reqs.requires_fast_context:
        required_ctx_keys = {"quote", "mark", "depth", "instrument"}
        if not required_ctx_keys.issubset(snap.context.keys()):
            return None, "FAST_CONTEXT_MISSING"

    return (
        StrategyEvaluationInput(
            generation_id=generation.generation_id,
            cycle_ms=generation.cycle_ms,
            bar_cutoff_ms=generation.bar_cutoff_ms,
            symbol=symbol,
            evidence_lane=generation.evidence_lane,
            source_origin=generation.source_origin,
            source_publication_sha256=generation.source_publication_sha256,
            bars=validated_bars,
            funding=causal_funding,
            oi=causal_oi,
            context=snap.context,
            prior_card=prior_card,
            drain_only=drain_only,
            certified_oi=snap.certified_oi if spec.strategy_id == SQUEEZE_OI_SHADOW_V1 else None,
        ),
        None,
    )


def discover_multi_horizon(
    generation: SharedMarketGeneration,
) -> tuple[HorizonCandidateV1, ...]:
    """Evaluate every admitted research mechanism against one existing publication."""
    router = RegimeRouterV2()
    candidates = []
    for symbol in generation.symbols:
        # Both regime frames are already validated by the medium lane's data requirements.
        regime_inputs, _ = slice_for_strategy(generation, SWING_MEDIUM_SPEC, symbol)
        if regime_inputs is None:
            continue
        route = router.route(regime_inputs)
        for strategy_id in route.eligible_strategy_ids:
            spec = DEFAULT_STRATEGY_CATALOG.get(strategy_id, "1").spec
            inputs, _ = slice_for_strategy(generation, spec, symbol)
            if inputs is None:
                continue
            evaluate = intraday_candidate if strategy_id in SHADOW_STRATEGY_IDS else swing_candidate
            try:
                candidate = evaluate(inputs, spec, route.state.direction)
            except StrategyContractError:
                continue
            if candidate is not None:
                candidates.append(candidate)
    return tuple(candidates)


@dataclass(frozen=True, slots=True)
class EligibleOutcome:
    strategy_id: str
    strategy_version: str
    spec_sha256: str
    symbol: str
    status: str
    card_id: str | None
    episode_id: str | None
    episode_state: str | None
    journal_path: str | None
    is_legacy_b2: bool
    reason: str | None = None
    card: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class DrainOutcome:
    strategy_id: str
    strategy_version: str
    spec_sha256: str
    lane: str
    symbol: str
    status: str
    card_id: str | None
    episode_id: str | None
    episode_state: str | None
    journal_path: str | None
    occupied_symbol_for_cycle: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ShadowOutcome:
    strategy_id: str
    strategy_version: str
    spec_sha256: str
    symbol: str
    status: str
    card_id: str | None
    episode_id: str | None
    episode_state: str | None
    journal_path: str | None
    reason: str | None = None
    error_type: str | None = None
    card_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class CycleResult:
    """Immutable receipt of one S9 multi-strategy cycle (complete, partial-halted, or recovered)."""

    cycle_ms: int
    bar_cutoff_ms: int
    generation_id: str
    acquisition_calls: int
    network_savings_claimed: bool
    rolling_cache_retention_unchanged: bool
    selection_identity: Mapping[str, Any]
    eligible_outcomes: tuple[EligibleOutcome, ...]
    production_card_ids: tuple[str, ...]
    drain_outcomes: tuple[DrainOutcome, ...]
    shadow_outcomes: tuple[ShadowOutcome, ...]
    episode_position_disclaimer: str = EPISODE_DOMAIN_DISCLAIMER
    cycle_id: str = ""
    cycle_status: str = "CYCLE_COMPLETED"
    publication_suppressed: bool = False
    logical_publication_id: str | None = None
    cycle_receipt_id: str | None = None
    cycle_receipt_path: str | None = None
    committed_card_ids: tuple[str, ...] = ()
    completed_steps: tuple[Mapping[str, Any], ...] = ()
    pending_steps: tuple[Mapping[str, Any], ...] = ()
    halt_classification: str | None = None
    halt_error_code: str | None = None
    deferred_next_generation: Mapping[str, Any] | None = None
    cycle_boundary_identity: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    recovery_identity_id: str | None = None
    recovery_identity: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    final_publication_approved: bool = False
    final_publication_approval: Mapping[str, Any] | None = None
    dedup_scope: str = DEDUP_SCOPE_IN_PROCESS
    external_delivery_wired: bool = False
    cross_database_atomicity_claimed: bool = False
    reconciled_from_restart: bool = False


class _MidCycleHaltSignal(Exception):
    """Internal control-flow signal raised inside before_commit to roll back an uncommitted symbol."""

    def __init__(self, verdict: MidCycleGuardVerdict) -> None:
        super().__init__(verdict.error_code or verdict.classification)
        self.verdict = verdict


class _FinalPublicationBlockedError(SelectionError):
    """Internal fail-closed SelectionError raised inside receipt before_commit when final approval fails."""

    def __init__(self, verdict: FinalPublicationApprovalVerdict) -> None:
        super().__init__(
            verdict.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
            verdict.error_detail or "",
        )
        self.verdict = verdict


class _RecoveryAmbiguityError(Exception):
    """Internal signal for ambiguous or non-reconstructible restart state."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _bounded_error_text(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:240]


def _pending_step_dict(lane: str, strategy_id: str, strategy_version: str, symbol: str) -> dict[str, Any]:
    return {
        "lane": lane,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "symbol": symbol,
    }


def _completed_step_from_drain(entry: CatalogEntry, outcome: DrainOutcome) -> dict[str, Any]:
    return {
        "lane": "DRAIN_ELIGIBLE",
        "strategy_id": outcome.strategy_id,
        "strategy_version": outcome.strategy_version,
        "spec_sha256": outcome.spec_sha256,
        "code_sha256": entry.spec.code_sha256,
        "symbol": outcome.symbol,
        "status": outcome.status,
        "card_id": outcome.card_id,
        "episode_id": outcome.episode_id,
        "episode_state": outcome.episode_state,
        "journal_path": outcome.journal_path,
        "is_legacy_b2": entry.is_legacy_b2,
        "occupied_symbol_for_cycle": outcome.occupied_symbol_for_cycle,
        "reason": outcome.reason,
    }


def _completed_step_from_eligible(entry: CatalogEntry, outcome: EligibleOutcome) -> dict[str, Any]:
    return {
        "lane": "ELIGIBLE",
        "strategy_id": outcome.strategy_id,
        "strategy_version": outcome.strategy_version,
        "spec_sha256": outcome.spec_sha256,
        "code_sha256": entry.spec.code_sha256,
        "symbol": outcome.symbol,
        "status": outcome.status,
        "card_id": outcome.card_id,
        "episode_id": outcome.episode_id,
        "episode_state": outcome.episode_state,
        "journal_path": outcome.journal_path,
        "is_legacy_b2": outcome.is_legacy_b2,
        "occupied_symbol_for_cycle": False,
        "reason": outcome.reason,
    }


def _shadow_summary_dict(outcome: ShadowOutcome) -> dict[str, Any]:
    return {
        "strategy_id": outcome.strategy_id,
        "strategy_version": outcome.strategy_version,
        "spec_sha256": outcome.spec_sha256,
        "symbol": outcome.symbol,
        "status": outcome.status,
        "card_id": outcome.card_id,
        "episode_id": outcome.episode_id,
        "episode_state": outcome.episode_state,
        "journal_path": outcome.journal_path,
        "reason": outcome.reason,
        "error_type": outcome.error_type,
        **({"card_sha256": outcome.card_sha256} if outcome.card_sha256 is not None else {}),
    }


def _cycle_result_from_receipt(
    receipt: Mapping[str, Any],
    *,
    receipt_path: Path,
    acquisition_calls: int,
    reconciled_from_restart: bool,
) -> CycleResult:
    """Deterministically reconstruct a frozen CycleResult from a verified V2 cycle receipt."""
    bdict = receipt["boundary_identity"]
    completed = tuple(freeze_value(s) for s in receipt.get("completed_steps", ()))
    pending = tuple(freeze_value(s) for s in receipt.get("pending_steps", ()))
    drain_outs: list[DrainOutcome] = []
    elig_outs: list[EligibleOutcome] = []
    for step in receipt.get("completed_steps", ()):
        if step["lane"] == "DRAIN_ELIGIBLE":
            drain_outs.append(
                DrainOutcome(
                    strategy_id=step["strategy_id"],
                    strategy_version=step["strategy_version"],
                    spec_sha256=step["spec_sha256"],
                    lane="ELIGIBLE",
                    symbol=step["symbol"],
                    status=step["status"],
                    card_id=step.get("card_id"),
                    episode_id=step.get("episode_id"),
                    episode_state=step.get("episode_state"),
                    journal_path=step.get("journal_path"),
                    occupied_symbol_for_cycle=bool(step.get("occupied_symbol_for_cycle", False)),
                    reason=step.get("reason"),
                )
            )
        elif step["lane"] == "ELIGIBLE":
            elig_outs.append(
                EligibleOutcome(
                    strategy_id=step["strategy_id"],
                    strategy_version=step["strategy_version"],
                    spec_sha256=step["spec_sha256"],
                    symbol=step["symbol"],
                    status=step["status"],
                    card_id=step.get("card_id"),
                    episode_id=step.get("episode_id"),
                    episode_state=step.get("episode_state"),
                    journal_path=step.get("journal_path"),
                    is_legacy_b2=bool(step.get("is_legacy_b2", False)),
                    reason=step.get("reason"),
                )
            )
    shadow_outs = tuple(
        ShadowOutcome(
            strategy_id=s["strategy_id"],
            strategy_version=s["strategy_version"],
            spec_sha256=s["spec_sha256"],
            symbol=s["symbol"],
            status=s["status"],
            card_id=s.get("card_id"),
            episode_id=s.get("episode_id"),
            episode_state=s.get("episode_state"),
            journal_path=s.get("journal_path"),
            reason=s.get("reason"),
            error_type=s.get("error_type"),
            card_sha256=s.get("card_sha256"),
        )
        for s in receipt.get("shadow_outcomes", ())
    )
    sel_ident = {
        "selection_id": bdict["selection_id"],
        "generation": bdict["selection_generation"],
        "canonical_sha256": bdict["selection_canonical_sha256"],
        "raw_sha256": bdict["selection_raw_sha256"],
        "is_default_fallback": bdict["is_default_fallback"],
        "accepted_at_cycle_ms": bdict["cycle_ms"],
        "approval_id": bdict["approval_id"],
        "approval_raw_sha256": bdict["approval_raw_sha256"],
        "eligible": bdict["eligible_identity"],
        "drain": bdict["drain_identities"],
        "shadow": bdict.get("shadow_identities", []),
    }
    return CycleResult(
        cycle_ms=int(bdict["cycle_ms"]),
        bar_cutoff_ms=int(bdict["bar_cutoff_ms"]),
        generation_id=str(bdict["generation_id"]),
        acquisition_calls=acquisition_calls,
        network_savings_claimed=False,
        rolling_cache_retention_unchanged=True,
        selection_identity=freeze_value(sel_ident),
        eligible_outcomes=tuple(elig_outs),
        production_card_ids=tuple(receipt.get("production_card_ids_deduped", ())),
        drain_outcomes=tuple(drain_outs),
        shadow_outcomes=shadow_outs,
        cycle_id=str(receipt["cycle_id"]),
        cycle_status=str(receipt["status"]),
        publication_suppressed=bool(receipt["publication_suppressed"]),
        logical_publication_id=receipt.get("logical_publication_id"),
        cycle_receipt_id=str(receipt["receipt_id"]),
        cycle_receipt_path=str(receipt_path),
        committed_card_ids=tuple(receipt.get("committed_card_ids", ())),
        completed_steps=completed,
        pending_steps=pending,
        halt_classification=receipt.get("halt_classification"),
        halt_error_code=receipt.get("halt_error_code"),
        deferred_next_generation=(
            freeze_value(receipt["deferred_next_generation"])
            if receipt.get("deferred_next_generation") is not None
            else None
        ),
        cycle_boundary_identity=freeze_value(bdict),
        recovery_identity_id=receipt.get("recovery_identity_id"),
        recovery_identity=(
            freeze_value(receipt["recovery_identity"])
            if receipt.get("recovery_identity") is not None
            else MappingProxyType({})
        ),
        final_publication_approved=bool(
            isinstance(receipt.get("final_publication_approval"), Mapping)
            and receipt["final_publication_approval"].get("approved") is True
            and not bool(receipt["publication_suppressed"])
        ),
        final_publication_approval=(
            freeze_value(receipt["final_publication_approval"])
            if receipt.get("final_publication_approval") is not None
            else None
        ),
        dedup_scope=str(receipt.get("dedup_scope", DEDUP_SCOPE_IN_PROCESS)),
        external_delivery_wired=False,
        cross_database_atomicity_claimed=False,
        reconciled_from_restart=reconciled_from_restart,
    )


class _ReadOnlyVerificationInputProvider:
    """Fail-closed placeholder SharedInputProvider for read-only publication verifiers."""

    @property
    def acquisition_count(self) -> int:
        return 0

    def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
        raise RuntimeExecutionError(
            "READONLY_VERIFIER_WRITE_FORBIDDEN",
            "read-only verifier cannot acquire inputs or execute cycles",
        )


class StrategyRuntime:
    """Orchestrates cycle-boundary selection, shared input acquisition, drain, eligible, and shadow lanes."""

    def __init__(
        self,
        *,
        catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
        selection_manager: SelectionManager,
        input_provider: SharedInputProvider,
        shadow_root: Path,
        legacy_state_dir: Path | None = None,
        readonly_verifier: bool = False,
    ) -> None:
        self._catalog = catalog
        self._selection_manager = selection_manager
        self._input_provider = input_provider
        self._shadow_root = Path(shadow_root)
        self._legacy_state_dir = Path(legacy_state_dir) if legacy_state_dir is not None else None
        self._readonly_verifier = bool(readonly_verifier)
        self._v2_journals: dict[Path, StrategyJournalV2] = {}
        self._receipt_store: CycleReceiptStoreV2 | None = None

    @classmethod
    def for_readonly_verification(
        cls,
        *,
        shadow_root: Path,
        selection_manager: SelectionManager,
        catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    ) -> StrategyRuntime:
        """Construct a zero-side-effect, strictly read-only publication verifier."""
        return cls(
            catalog=catalog,
            selection_manager=selection_manager,
            input_provider=_ReadOnlyVerificationInputProvider(),
            shadow_root=shadow_root,
            legacy_state_dir=None,
            readonly_verifier=True,
        )

    @property
    def readonly_verifier(self) -> bool:
        return self._readonly_verifier

    @contextmanager
    def _acquire_writer_locks(self, *, create_dirs: bool) -> Iterator[None]:
        """Acquire exclusive process-boundary writer locks in canonical (dev, ino) order.

        Uses the exact canonical quant_core.cli.scan_lock on legacy_state_dir (protecting
        decision.sqlite across S9 cycles/reconciliation and all legacy B2 CLI writers) and
        shadow_root (protecting V2 cycle receipts/journals) without nested lock deadlock.
        """
        candidates: list[Path] = []
        if self._legacy_state_dir is not None:
            leg = Path(os.path.abspath(self._legacy_state_dir))
            if not leg.exists() and create_dirs:
                private_state(leg)
            if leg.exists():
                candidates.append(leg)
        sh = Path(os.path.abspath(self._shadow_root))
        if not FORBIDDEN_PATH_COMPONENTS.intersection(sh.parts):
            if not sh.exists() and create_dirs:
                with suppress(OSError, SourceBlocked):
                    private_state(sh)
            if sh.exists():
                candidates.append(sh)

        keyed: dict[tuple[int, int], Path] = {}
        for target in candidates:
            try:
                info = os.lstat(target)
            except OSError as exc:
                raise RuntimeExecutionError("WRITER_LOCK_DIR_INVALID", str(target)) from exc
            if not stat.S_ISDIR(info.st_mode):
                raise RuntimeExecutionError("WRITER_LOCK_DIR_INVALID", str(target))
            keyed[(info.st_dev, info.st_ino)] = target

        with ExitStack() as stack:
            for key in sorted(keyed):
                try:
                    stack.enter_context(scan_lock(keyed[key]))
                except SourceBlocked as exc:
                    raise RuntimeExecutionError(exc.code, str(keyed[key])) from exc
            yield

    @property
    def catalog(self) -> StrategyCatalog:
        return self._catalog

    @property
    def selection_manager(self) -> SelectionManager:
        return self._selection_manager

    @property
    def cycle_receipt_path(self) -> Path:
        return cycle_receipt_store_path(self._shadow_root)

    def _open_receipt_store(self, *, create: bool = True) -> CycleReceiptStoreV2:
        path = self.cycle_receipt_path
        if self._receipt_store is not None and path.exists():
            return self._receipt_store
        store = CycleReceiptStoreV2(path, create=create)
        self._receipt_store = store
        return store

    def _read_receipt_store_if_exists(self) -> CycleReceiptReaderV2 | None:
        path = self.cycle_receipt_path
        if not path.exists():
            return None
        reader = CycleReceiptReaderV2(path)
        reader.refresh()
        return reader

    def _open_legacy_journal(self) -> Journal:
        require_contract(self._legacy_state_dir is not None, "LEGACY_STATE_DIR_REQUIRED")
        assert self._legacy_state_dir is not None
        jpath = self._legacy_state_dir / "decision.sqlite"
        if jpath.exists():
            CoreJournalReader(jpath).refresh()
        return Journal(jpath, create=True, policy=DEFAULT_POLICY)

    def _open_v2_journal(
        self,
        entry: CatalogEntry,
        identity: StrategyIdentity,
        *,
        lane: str,
        create: bool = True,
    ) -> StrategyJournalV2:
        path = strategy_journal_path(self._shadow_root, identity, lane=lane)
        cached = self._v2_journals.get(path)
        if cached is not None and path.exists():
            return cached
        init_mode = "SHADOW_OBSERVATION" if lane == "SHADOW" else "ELIGIBLE"
        journal = StrategyJournalV2(
            path,
            spec=entry.spec,
            lane=lane,
            initial_observation_mode=init_mode,
            create=create,
        )
        self._v2_journals[path] = journal
        return journal

    def run_cycle(
        self,
        cycle_ms: int,
        *,
        now_utc: datetime | None = None,
        symbols: Sequence[str] | None = None,
        before_commit_hooks: Mapping[tuple[str, str, str], Callable[[], None]] | None = None,
        receipt_before_commit_hooks: Mapping[tuple[str, str], Callable[[], None]] | None = None,
    ) -> CycleResult:
        """Execute one cycle with immutable cycle-boundary identity, durable V2 receipts, and safe partial-halt."""
        if self._readonly_verifier:
            raise RuntimeExecutionError(
                "READONLY_VERIFIER_WRITE_FORBIDDEN",
                "read-only verifier cannot execute cycles",
            )
        with self._acquire_writer_locks(create_dirs=True):
            return self._run_cycle_locked(
                cycle_ms,
                now_utc=now_utc,
                symbols=symbols,
                before_commit_hooks=before_commit_hooks,
                receipt_before_commit_hooks=receipt_before_commit_hooks,
            )

    def _run_cycle_locked(
        self,
        cycle_ms: int,
        *,
        now_utc: datetime | None = None,
        symbols: Sequence[str] | None = None,
        before_commit_hooks: Mapping[tuple[str, str, str], Callable[[], None]] | None = None,
        receipt_before_commit_hooks: Mapping[tuple[str, str], Callable[[], None]] | None = None,
    ) -> CycleResult:
        require_exact_int(cycle_ms, "cycle_ms", minimum=1)
        hooks = before_commit_hooks or {}
        rhooks = receipt_before_commit_hooks or {}

        # 0. Block advancing to a new cycle while an earlier cycle remains unresolved/partial-halted.
        existing_reader = self._read_receipt_store_if_exists()
        if existing_reader is not None:
            unresolved = existing_reader.latest_unresolved_cycle()
            if unresolved is not None and int(unresolved["boundary_identity"]["cycle_ms"]) != cycle_ms:
                raise RuntimeExecutionError(
                    "UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION",
                    f"cycle_id={unresolved['cycle_id']} status={unresolved['status']}",
                )

        # 1. Atomic selection + approval validation at cycle boundary (pinned immutably for this cycle).
        snapshot: ActiveSelectionSnapshot = self._selection_manager.reload_at_cycle_boundary(
            cycle_ms=cycle_ms,
            now_utc=now_utc,
        )
        sel = snapshot.selection

        requested_subset = set(symbols) if symbols is not None else None
        all_symbols_set: set[str] = set()
        for slot in (sel.eligible, *sel.drain, *sel.shadow):
            for sym in slot.symbols:
                if requested_subset is None or sym in requested_subset:
                    all_symbols_set.add(sym)
        target_symbols = tuple(sorted(all_symbols_set))

        planned_steps: list[tuple[str, str, str, str]] = []
        for dslot in sel.drain:
            if dslot.lane != "ELIGIBLE":
                continue
            for sym in dslot.symbols:
                if requested_subset is None or sym in requested_subset:
                    planned_steps.append(
                        ("DRAIN_ELIGIBLE", dslot.identity.strategy_id, dslot.identity.strategy_version, sym)
                    )
        e_slot = sel.eligible
        e_entry = self._catalog.get(e_slot.identity.strategy_id, e_slot.identity.strategy_version)
        e_syms = tuple(s for s in e_slot.symbols if requested_subset is None or s in requested_subset)
        for sym in e_syms:
            planned_steps.append(("ELIGIBLE", e_slot.identity.strategy_id, e_slot.identity.strategy_version, sym))

        # 2. Single immutable shared input acquisition for the entire cycle.
        generation = self._input_provider.acquire(cycle_ms=cycle_ms, symbols=target_symbols)
        if snapshot.approval is None and not sel.is_default_fallback:
            require_contract(
                generation.evidence_lane == "SYNTHETIC_QA_ONLY",
                "UNAPPROVED_SELECTION_GENUINE_FORBIDDEN",
                generation.evidence_lane,
            )
        if not e_entry.is_legacy_b2:
            require_contract(
                self._catalog.allow_synthetic_eligible_for_offline_test
                and e_entry.is_synthetic_fixture,
                "NON_B2_ELIGIBLE_FORBIDDEN",
            )
            require_contract(
                generation.evidence_lane == "SYNTHETIC_QA_ONLY",
                "SYNTHETIC_ELIGIBLE_GENUINE_FORBIDDEN",
                generation.evidence_lane,
            )

        boundary = build_cycle_boundary_identity(
            snapshot,
            cycle_ms=generation.cycle_ms,
            bar_cutoff_ms=generation.bar_cutoff_ms,
            generation_id=generation.generation_id,
            source_publication_sha256=generation.source_publication_sha256,
            evidence_lane=generation.evidence_lane,
            source_origin=generation.source_origin,
            planned_steps=planned_steps,
        )
        boundary_dict = boundary.to_canonical_dict()

        # Check idempotent replay or unresolved conflict for this exact cycle / cycle_ms.
        if existing_reader is not None:
            prior_same = existing_reader.latest_for_cycle(boundary.cycle_id)
            if prior_same is not None:
                if prior_same["status"] in TERMINAL_COMPLETED_CYCLE_STATUSES:
                    # Final publication approval guard BEFORE re-exposing completed production card IDs.
                    pub_guard = self._selection_manager.verify_final_publication_approval(
                        boundary, now_utc=now_utc
                    )
                    if not pub_guard.approved:
                        raise SelectionError(
                            pub_guard.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                            pub_guard.error_detail or "",
                        )
                    return _cycle_result_from_receipt(
                        prior_same,
                        receipt_path=existing_reader.path,
                        acquisition_calls=generation.acquisition_calls,
                        reconciled_from_restart=False,
                    )
                if prior_same["status"] != "CYCLE_ABORTED_PRE_COMMIT":
                    raise RuntimeExecutionError(
                        "INCOMPLETE_CYCLE_REQUIRES_RECONCILIATION",
                        f"cycle_id={boundary.cycle_id} status={prior_same['status']}",
                    )
            prior_at_ms = existing_reader.latest_for_cycle_ms(generation.cycle_ms)
            if (
                prior_at_ms is not None
                and prior_at_ms["cycle_id"] != boundary.cycle_id
                and prior_at_ms["status"] != "CYCLE_ABORTED_PRE_COMMIT"
            ):
                raise RuntimeExecutionError(
                    "CYCLE_CONFLICT_AT_SAME_CYCLE_MS",
                    f"cycle_ms={generation.cycle_ms} existing={prior_at_ms['cycle_id']}",
                )

        deferred_next_gen: dict[str, Any] | None = None

        def _check_mid_cycle_guard() -> MidCycleGuardVerdict:
            nonlocal deferred_next_gen
            verdict = self._selection_manager.inspect_mid_cycle_state(
                snapshot, now_utc=now_utc, cycle_ms=cycle_ms
            )
            if verdict.classification == "NEXT_GENERATION_PENDING":
                deferred_next_gen = {
                    "selection_id": verdict.detected_selection_id,
                    "generation": verdict.detected_generation,
                    "selection_canonical_sha256": verdict.detected_selection_canonical_sha256,
                    "approval_id": verdict.detected_approval_id,
                }
            return verdict

        # Pre-commit guard BEFORE writing CYCLE_STARTED or committing any symbol.
        pre_verdict = _check_mid_cycle_guard()
        all_pending_dicts = [_pending_step_dict(*step) for step in boundary.planned_steps]
        if pre_verdict.halt_required:
            with suppress(Exception):
                store = self._open_receipt_store(create=True)
                store.append_event(
                    boundary_dict=boundary_dict,
                    status="CYCLE_ABORTED_PRE_COMMIT",
                    completed_steps=(),
                    pending_steps=all_pending_dicts,
                    committed_card_ids=(),
                    production_card_ids=(),
                    publication_suppressed=True,
                    logical_publication_id=None,
                    halt_classification=pre_verdict.classification,
                    halt_error_code=pre_verdict.error_code,
                    halt_error_detail=pre_verdict.error_detail,
                    before_commit=rhooks.get(("CYCLE_ABORTED_PRE_COMMIT", "*")),
                )
            raise SelectionError(
                pre_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                pre_verdict.error_detail or "",
            )

        # Capture exact pre-cycle legacy B2 baseline BEFORE writing CYCLE_STARTED or committing any symbol.
        legacy_baseline = self._capture_pre_cycle_legacy_baseline(boundary, generation)
        cycle_started_recon = (
            {"legacy_recovery_baseline": legacy_baseline} if legacy_baseline is not None else None
        )

        # Write-ahead durable CYCLE_STARTED receipt BEFORE any symbol commits (fail closed on persistence error).
        receipt_store = self._open_receipt_store(create=True)
        receipt_store.append_event(
            boundary_dict=boundary_dict,
            status="CYCLE_STARTED",
            completed_steps=(),
            pending_steps=all_pending_dicts,
            committed_card_ids=(),
            production_card_ids=(),
            publication_suppressed=True,
            logical_publication_id=None,
            deferred_next_generation=deferred_next_gen,
            reconciliation_detail=cycle_started_recon,
            before_commit=rhooks.get(("CYCLE_STARTED", "*")),
        )

        def _guarded_before_commit(user_hook: Callable[[], None] | None) -> Callable[[], None]:
            def _guard() -> None:
                if user_hook is not None:
                    user_hook()
                verdict = _check_mid_cycle_guard()
                if verdict.halt_required:
                    raise _MidCycleHaltSignal(verdict)

            return _guard

        completed_step_records: list[dict[str, Any]] = []
        remaining_pending: list[dict[str, Any]] = list(all_pending_dicts)
        committed_card_ids: list[str] = []
        drain_outcomes: list[DrainOutcome] = []
        eligible_outcomes: list[EligibleOutcome] = []
        draining_eligible_occupied: set[str] = set()

        def _handle_step_failure(
            *,
            halt_classification: str,
            halt_error_code: str,
            halt_error_detail: str,
            original_exc: BaseException,
        ) -> CycleResult:
            has_committed_write = any(s.get("card_id") is not None for s in completed_step_records)
            if not has_committed_write:
                with suppress(Exception):
                    receipt_store.append_event(
                        boundary_dict=boundary_dict,
                        status="CYCLE_ABORTED_PRE_COMMIT",
                        completed_steps=completed_step_records,
                        pending_steps=remaining_pending,
                        committed_card_ids=(),
                        production_card_ids=(),
                        publication_suppressed=True,
                        logical_publication_id=None,
                        halt_classification=halt_classification,
                        halt_error_code=halt_error_code,
                        halt_error_detail=halt_error_detail,
                        deferred_next_generation=deferred_next_gen,
                        before_commit=rhooks.get(("CYCLE_ABORTED_PRE_COMMIT", "*")),
                    )
                raise original_exc

            # At least one prior symbol committed: preserve committed journal rows untouched,
            # persist durable CYCLE_PARTIAL_HALTED receipt, and suppress complete-success publication.
            dedup_committed = tuple(dict.fromkeys(committed_card_ids))
            halted_receipt = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_PARTIAL_HALTED",
                completed_steps=completed_step_records,
                pending_steps=remaining_pending,
                committed_card_ids=dedup_committed,
                production_card_ids=(),
                publication_suppressed=True,
                logical_publication_id=None,
                halt_classification=halt_classification,
                halt_error_code=halt_error_code,
                halt_error_detail=halt_error_detail,
                deferred_next_generation=deferred_next_gen,
                before_commit=rhooks.get(("CYCLE_PARTIAL_HALTED", "*")),
            )
            return CycleResult(
                cycle_ms=generation.cycle_ms,
                bar_cutoff_ms=generation.bar_cutoff_ms,
                generation_id=generation.generation_id,
                acquisition_calls=generation.acquisition_calls,
                network_savings_claimed=generation.network_savings_claimed,
                rolling_cache_retention_unchanged=generation.rolling_cache_retention_unchanged,
                selection_identity=freeze_value(snapshot.auditable_identity()),
                eligible_outcomes=tuple(eligible_outcomes),
                production_card_ids=(),
                drain_outcomes=tuple(drain_outcomes),
                shadow_outcomes=(),
                cycle_id=boundary.cycle_id,
                cycle_status="CYCLE_PARTIAL_HALTED",
                publication_suppressed=True,
                logical_publication_id=None,
                cycle_receipt_id=str(halted_receipt["receipt_id"]),
                cycle_receipt_path=str(receipt_store.path),
                committed_card_ids=dedup_committed,
                completed_steps=tuple(freeze_value(s) for s in completed_step_records),
                pending_steps=tuple(freeze_value(s) for s in remaining_pending),
                halt_classification=halt_classification,
                halt_error_code=halt_error_code,
                deferred_next_generation=(
                    freeze_value(deferred_next_gen) if deferred_next_gen is not None else None
                ),
                cycle_boundary_identity=freeze_value(boundary_dict),
                recovery_identity_id=str(halted_receipt["recovery_identity_id"]),
                recovery_identity=freeze_value(halted_receipt["recovery_identity"]),
                final_publication_approved=False,
                final_publication_approval=None,
                dedup_scope=DEDUP_SCOPE_IN_PROCESS,
                external_delivery_wired=False,
                cross_database_atomicity_claimed=False,
                reconciled_from_restart=False,
            )

        # 3. Drain lane (ELIGIBLE drains participate in cycle steps; SHADOW drains stay isolated).
        shadow_drain_slots: list[tuple[CatalogEntry, SelectionSlot, tuple[str, ...]]] = []
        for dslot in sel.drain:
            d_entry = self._catalog.get(dslot.identity.strategy_id, dslot.identity.strategy_version)
            d_syms = tuple(s for s in dslot.symbols if requested_subset is None or s in requested_subset)
            if dslot.lane == "SHADOW":
                shadow_drain_slots.append((d_entry, dslot, d_syms))
                continue
            for sym in d_syms:
                step_verdict = _check_mid_cycle_guard()
                if step_verdict.halt_required:
                    return _handle_step_failure(
                        halt_classification=step_verdict.classification,
                        halt_error_code=step_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                        halt_error_detail=step_verdict.error_detail or "",
                        original_exc=SelectionError(
                            step_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                            step_verdict.error_detail or "",
                        ),
                    )
                hook = hooks.get((dslot.identity.strategy_id, dslot.identity.strategy_version, sym))
                try:
                    outcome = self._run_eligible_drain_symbol(
                        d_entry,
                        dslot,
                        generation,
                        sym,
                        before_commit=_guarded_before_commit(hook),
                    )
                except _MidCycleHaltSignal as sig:
                    return _handle_step_failure(
                        halt_classification=sig.verdict.classification,
                        halt_error_code=sig.verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                        halt_error_detail=sig.verdict.error_detail or "",
                        original_exc=SelectionError(
                            sig.verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                            sig.verdict.error_detail or "",
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 — fail closed with partial-halt receipt if prior commits exist
                    return _handle_step_failure(
                        halt_classification="TRANSIENT_FAILURE",
                        halt_error_code=str(getattr(exc, "code", type(exc).__name__)),
                        halt_error_detail=_bounded_error_text(exc),
                        original_exc=exc,
                    )

                if outcome.occupied_symbol_for_cycle:
                    draining_eligible_occupied.add(sym)
                drain_outcomes.append(outcome)
                completed_step_records.append(_completed_step_from_drain(d_entry, outcome))
                remaining_pending.pop(0)
                if outcome.card_id is not None:
                    committed_card_ids.append(outcome.card_id)
                receipt_store.append_event(
                    boundary_dict=boundary_dict,
                    status="STEP_COMMITTED",
                    completed_steps=completed_step_records,
                    pending_steps=remaining_pending,
                    committed_card_ids=committed_card_ids,
                    production_card_ids=(),
                    publication_suppressed=True,
                    logical_publication_id=None,
                    deferred_next_generation=deferred_next_gen,
                    before_commit=rhooks.get(("STEP_COMMITTED", sym)),
                )

        # 4. Eligible lane: B2 exact legacy delegation via SharedGenerationSnapshotAdapter
        #    OR offline synthetic eligible V2 fixture.
        production_card_ids: list[str] = []
        for sym in e_syms:
            step_verdict = _check_mid_cycle_guard()
            if step_verdict.halt_required:
                return _handle_step_failure(
                    halt_classification=step_verdict.classification,
                    halt_error_code=step_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                    halt_error_detail=step_verdict.error_detail or "",
                    original_exc=SelectionError(
                        step_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                        step_verdict.error_detail or "",
                    ),
                )

            if sel.conflict_policy == "EXCLUSIVE_PER_SYMBOL" and sym in draining_eligible_occupied:
                e_out = EligibleOutcome(
                    strategy_id=e_slot.identity.strategy_id,
                    strategy_version=e_slot.identity.strategy_version,
                    spec_sha256=e_slot.identity.spec_sha256,
                    symbol=sym,
                    status="DEFERRED_BY_DRAINING_EPISODE",
                    card_id=None,
                    episode_id=None,
                    episode_state=None,
                    journal_path=None,
                    is_legacy_b2=e_entry.is_legacy_b2,
                    reason="EXCLUSIVE_PER_SYMBOL_DRAIN_ACTIVE",
                )
            else:
                hook = hooks.get((e_slot.identity.strategy_id, e_slot.identity.strategy_version, sym))
                guarded_hook = _guarded_before_commit(hook)
                try:
                    if e_entry.is_legacy_b2:
                        e_out = self._run_legacy_b2_eligible(
                            e_entry, generation, sym, before_commit=guarded_hook
                        )
                    else:
                        e_out = self._run_synthetic_v2_eligible(
                            e_entry, e_slot, generation, sym, before_commit=guarded_hook
                        )
                except _MidCycleHaltSignal as sig:
                    return _handle_step_failure(
                        halt_classification=sig.verdict.classification,
                        halt_error_code=sig.verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                        halt_error_detail=sig.verdict.error_detail or "",
                        original_exc=SelectionError(
                            sig.verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                            sig.verdict.error_detail or "",
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 — fail closed with partial-halt receipt if prior commits exist
                    return _handle_step_failure(
                        halt_classification="TRANSIENT_FAILURE",
                        halt_error_code=str(getattr(exc, "code", type(exc).__name__)),
                        halt_error_detail=_bounded_error_text(exc),
                        original_exc=exc,
                    )

            eligible_outcomes.append(e_out)
            completed_step_records.append(_completed_step_from_eligible(e_entry, e_out))
            remaining_pending.pop(0)
            if e_out.card_id is not None:
                committed_card_ids.append(e_out.card_id)
                production_card_ids.append(e_out.card_id)
            receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="STEP_COMMITTED",
                completed_steps=completed_step_records,
                pending_steps=remaining_pending,
                committed_card_ids=committed_card_ids,
                production_card_ids=(),
                publication_suppressed=True,
                logical_publication_id=None,
                deferred_next_generation=deferred_next_gen,
                before_commit=rhooks.get(("STEP_COMMITTED", sym)),
            )

        # 5. Shadow drain + shadow lane: completely isolated; exceptions NEVER block or alter B2/eligible lane.
        for d_entry, dslot, d_syms in shadow_drain_slots:
            for sym in d_syms:
                hook = hooks.get((dslot.identity.strategy_id, dslot.identity.strategy_version, sym))
                drain_outcomes.append(
                    self._run_shadow_drain_symbol(
                        d_entry, dslot, generation, sym, before_commit=hook
                    )
                )

        shadow_outcomes: list[ShadowOutcome] = []
        for s_slot in sel.shadow:
            s_entry = self._catalog.get(s_slot.identity.strategy_id, s_slot.identity.strategy_version)
            s_syms = tuple(s for s in s_slot.symbols if requested_subset is None or s in requested_subset)
            for sym in s_syms:
                hook = hooks.get((s_slot.identity.strategy_id, s_slot.identity.strategy_version, sym))
                s_out = self._run_shadow_isolated(
                    s_entry, s_slot, generation, sym, before_commit=hook
                )
                shadow_outcomes.append(s_out)

        dedup_prod_ids = tuple(dict.fromkeys(production_card_ids))
        dedup_committed_ids = tuple(dict.fromkeys(committed_card_ids))

        # 6. Explicit fail-closed Final Publication Approval Guard BEFORE and INSIDE publication commit.
        pub_guard_pre = self._selection_manager.verify_final_publication_approval(
            boundary, now_utc=now_utc
        )
        if pub_guard_pre.deferred_next_generation is not None:
            deferred_next_gen = dict(pub_guard_pre.deferred_next_generation)

        def _record_publication_blocked(
            denied_verdict: FinalPublicationApprovalVerdict,
        ) -> CycleResult:
            blocked_receipt = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_PUBLICATION_BLOCKED",
                completed_steps=completed_step_records,
                pending_steps=(),
                committed_card_ids=dedup_committed_ids,
                production_card_ids=(),
                publication_suppressed=True,
                logical_publication_id=None,
                halt_classification=denied_verdict.classification,
                halt_error_code=denied_verdict.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                halt_error_detail=denied_verdict.error_detail,
                deferred_next_generation=deferred_next_gen,
                shadow_outcomes=[_shadow_summary_dict(s) for s in shadow_outcomes],
                final_publication_approval=denied_verdict.to_canonical_dict(),
                before_commit=rhooks.get(("CYCLE_PUBLICATION_BLOCKED", "*")),
            )
            return CycleResult(
                cycle_ms=generation.cycle_ms,
                bar_cutoff_ms=generation.bar_cutoff_ms,
                generation_id=generation.generation_id,
                acquisition_calls=generation.acquisition_calls,
                network_savings_claimed=generation.network_savings_claimed,
                rolling_cache_retention_unchanged=generation.rolling_cache_retention_unchanged,
                selection_identity=freeze_value(snapshot.auditable_identity()),
                eligible_outcomes=tuple(eligible_outcomes),
                production_card_ids=(),
                drain_outcomes=tuple(drain_outcomes),
                shadow_outcomes=tuple(shadow_outcomes),
                cycle_id=boundary.cycle_id,
                cycle_status="CYCLE_PUBLICATION_BLOCKED",
                publication_suppressed=True,
                logical_publication_id=None,
                cycle_receipt_id=str(blocked_receipt["receipt_id"]),
                cycle_receipt_path=str(receipt_store.path),
                committed_card_ids=dedup_committed_ids,
                completed_steps=tuple(freeze_value(s) for s in completed_step_records),
                pending_steps=(),
                halt_classification=denied_verdict.classification,
                halt_error_code=denied_verdict.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                deferred_next_generation=(
                    freeze_value(deferred_next_gen) if deferred_next_gen is not None else None
                ),
                cycle_boundary_identity=freeze_value(boundary_dict),
                recovery_identity_id=str(blocked_receipt["recovery_identity_id"]),
                recovery_identity=freeze_value(blocked_receipt["recovery_identity"]),
                final_publication_approved=False,
                final_publication_approval=freeze_value(denied_verdict.to_canonical_dict()),
                dedup_scope=DEDUP_SCOPE_IN_PROCESS,
                external_delivery_wired=False,
                cross_database_atomicity_claimed=False,
                reconciled_from_restart=False,
            )

        if not pub_guard_pre.approved:
            return _record_publication_blocked(pub_guard_pre)

        user_pub_hook = rhooks.get(("CYCLE_COMPLETED", "*"))

        def _guarded_publish_commit() -> None:
            if user_pub_hook is not None:
                user_pub_hook()
            tx_verdict = self._selection_manager.verify_final_publication_approval(
                boundary, now_utc=now_utc
            )
            if not tx_verdict.approved:
                raise _FinalPublicationBlockedError(tx_verdict)

        logical_pub_id = compute_cycle_logical_publication_id(boundary.cycle_id, dedup_prod_ids)
        try:
            completed_receipt = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_COMPLETED",
                completed_steps=completed_step_records,
                pending_steps=(),
                committed_card_ids=dedup_committed_ids,
                production_card_ids=dedup_prod_ids,
                publication_suppressed=False,
                logical_publication_id=logical_pub_id,
                deferred_next_generation=deferred_next_gen,
                shadow_outcomes=[_shadow_summary_dict(s) for s in shadow_outcomes],
                final_publication_approval=pub_guard_pre.to_canonical_dict(),
                before_commit=_guarded_publish_commit,
            )
        except _FinalPublicationBlockedError as exc:
            return _record_publication_blocked(exc.verdict)

        return CycleResult(
            cycle_ms=generation.cycle_ms,
            bar_cutoff_ms=generation.bar_cutoff_ms,
            generation_id=generation.generation_id,
            acquisition_calls=generation.acquisition_calls,
            network_savings_claimed=generation.network_savings_claimed,
            rolling_cache_retention_unchanged=generation.rolling_cache_retention_unchanged,
            selection_identity=freeze_value(snapshot.auditable_identity()),
            eligible_outcomes=tuple(eligible_outcomes),
            production_card_ids=dedup_prod_ids,
            drain_outcomes=tuple(drain_outcomes),
            shadow_outcomes=tuple(shadow_outcomes),
            cycle_id=boundary.cycle_id,
            cycle_status="CYCLE_COMPLETED",
            publication_suppressed=False,
            logical_publication_id=logical_pub_id,
            cycle_receipt_id=str(completed_receipt["receipt_id"]),
            cycle_receipt_path=str(receipt_store.path),
            committed_card_ids=dedup_committed_ids,
            completed_steps=tuple(freeze_value(s) for s in completed_step_records),
            pending_steps=(),
            halt_classification=None,
            halt_error_code=None,
            deferred_next_generation=(
                freeze_value(deferred_next_gen) if deferred_next_gen is not None else None
            ),
            cycle_boundary_identity=freeze_value(boundary_dict),
            recovery_identity_id=str(completed_receipt["recovery_identity_id"]),
            recovery_identity=freeze_value(completed_receipt["recovery_identity"]),
            final_publication_approved=True,
            final_publication_approval=freeze_value(completed_receipt["final_publication_approval"]),
            dedup_scope=DEDUP_SCOPE_IN_PROCESS,
            external_delivery_wired=False,
            cross_database_atomicity_claimed=False,
            reconciled_from_restart=False,
        )

    def resolve_latest_publishable_cycle_id(self) -> str:
        """Read-only lookup of the latest cycle_id, failing closed if any unresolved or non-publishable cycle exists."""
        reader = self._read_receipt_store_if_exists()
        if reader is None:
            raise RuntimeExecutionError("CYCLE_NOT_PUBLISHABLE", "receipt store absent")
        unresolved = reader.latest_unresolved_cycle()
        if unresolved is not None:
            raise RuntimeExecutionError(
                "CYCLE_NOT_PUBLISHABLE",
                f"unresolved cycle_id={unresolved['cycle_id']} status={unresolved['status']}",
            )
        events = reader.events()
        if not events:
            raise RuntimeExecutionError("CYCLE_NOT_PUBLISHABLE", "receipt store empty")
        latest_cycle_id = str(events[-1]["cycle_id"])
        latest = reader.latest_for_cycle(latest_cycle_id)
        if (
            latest is None
            or latest["status"] not in TERMINAL_COMPLETED_CYCLE_STATUSES
            or latest.get("publication_suppressed") is not False
            or latest.get("logical_publication_id") is None
        ):
            raise RuntimeExecutionError(
                "CYCLE_NOT_PUBLISHABLE",
                f"cycle_id={latest_cycle_id} status={latest['status'] if latest else 'UNKNOWN'}",
            )
        return latest_cycle_id

    def verify_cycle_publishable(
        self,
        cycle_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Explicit fail-closed publication/visibility gate for a completed cycle receipt."""
        reader = self._read_receipt_store_if_exists()
        if reader is None:
            raise RuntimeExecutionError("CYCLE_NOT_PUBLISHABLE", "receipt store absent")
        latest = reader.latest_for_cycle(cycle_id)
        if latest is None:
            raise RuntimeExecutionError("CYCLE_NOT_PUBLISHABLE", f"unknown cycle_id={cycle_id}")
        if (
            latest["status"] not in TERMINAL_COMPLETED_CYCLE_STATUSES
            or latest.get("publication_suppressed") is not False
            or latest.get("logical_publication_id") is None
        ):
            raise RuntimeExecutionError(
                "CYCLE_NOT_PUBLISHABLE",
                f"cycle_id={cycle_id} status={latest['status']} suppressed={latest.get('publication_suppressed')}",
            )
        boundary = cycle_boundary_from_dict(latest["boundary_identity"])
        pub_guard = self._selection_manager.verify_final_publication_approval(
            boundary, now_utc=now_utc
        )
        if not pub_guard.approved:
            raise SelectionError(
                pub_guard.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                pub_guard.error_detail or "",
            )
        return {
            "cycle_id": latest["cycle_id"],
            "status": latest["status"],
            "cycle_receipt_id": latest["receipt_id"],
            "logical_publication_id": latest["logical_publication_id"],
            "recovery_identity_id": latest["recovery_identity_id"],
            "production_card_ids": list(latest.get("production_card_ids_deduped", ())),
            "final_publication_approval": pub_guard.to_canonical_dict(),
            "dedup_scope": latest.get("dedup_scope", DEDUP_SCOPE_IN_PROCESS),
            "external_delivery_wired": False,
            "cross_database_atomicity_claimed": False,
        }

    def _capture_pre_cycle_legacy_baseline(
        self,
        boundary: CycleBoundaryIdentity,
        generation: SharedMarketGeneration,
    ) -> dict[str, Any] | None:
        """Record exact pre-cycle legacy B2 decision.sqlite state & deterministic expected card IDs.

        Frozen legacy decision.sqlite cards do not carry cycle_id or cycle_ms; Engine.evaluate
        derives card_id deterministically from (symbol, market.evaluated_ms, market.source) and
        returns cached cards on repeated publications. Recording the pre-cycle append-only prefix
        and exact expected (card_id, evaluated_ms, receipt_sha256) inside hash-chained CYCLE_STARTED
        enables exact crash-after-commit-before-step-receipt proof while failing closed on prior-cycle
        same-publication ambiguity.
        """
        legacy_steps: list[tuple[str, str, str, str]] = []
        for step in boundary.planned_steps:
            lane, sid, ver, sym = step
            entry = self._catalog.get(sid, ver)
            if entry.is_legacy_b2:
                legacy_steps.append((lane, sid, ver, sym))
        if not legacy_steps:
            return None

        jpath = (
            self._legacy_state_dir / "decision.sqlite"
            if self._legacy_state_dir is not None
            else None
        )
        journal_existed = bool(jpath is not None and jpath.exists())
        reader = CoreJournalReader(jpath) if journal_existed and jpath is not None else None
        if reader is not None:
            reader.refresh()

        per_step: dict[str, dict[str, Any]] = {}
        for lane, sid, ver, sym in legacy_steps:
            cards = reader.cards(symbol=sym) if reader is not None else []
            pre_ids = [str(c["card_id"]) for c in cards]
            same_pub_ids = sorted(
                str(c["card_id"])
                for c in cards
                if isinstance(c.get("evaluation_receipt"), Mapping)
                and c["evaluation_receipt"].get("source_publication_sha256")
                == boundary.source_publication_sha256
            )
            snap = generation.symbols.get(sym)
            market = snap.legacy_market if snap is not None else None
            if market is not None:
                exp_eval_ms: int | None = int(market.evaluated_ms)
                exp_receipt_sha: str | None = str(b2_digest(market.source))
                exp_card_id: str | None = str(
                    b2_digest([sym, exp_eval_ms, market.source, None, None, None])
                )
                exp_scan_id = market.source.get("source_scan_id")
                exp_lineage = market.source.get("source_lineage")
            else:
                exp_eval_ms = None
                exp_receipt_sha = None
                exp_card_id = None
                exp_scan_id = None
                exp_lineage = None

            per_step[_legacy_step_key(lane, sid, ver, sym)] = {
                "lane": lane,
                "strategy_id": sid,
                "strategy_version": ver,
                "symbol": sym,
                "pre_existing_card_count": len(cards),
                "pre_existing_cards_digest": canonical_sha256(pre_ids),
                "pre_existing_latest_card_id": pre_ids[-1] if pre_ids else None,
                "pre_existing_latest_as_of": int(cards[-1]["evaluated_ms"]) if cards else None,
                "pre_existing_expected_card_present": (
                    exp_card_id in pre_ids if exp_card_id is not None else False
                ),
                "pre_existing_same_pub_card_ids": same_pub_ids,
                "expected_card_id": exp_card_id,
                "expected_evaluated_ms": exp_eval_ms,
                "expected_receipt_sha256": exp_receipt_sha,
                "expected_source_scan_id": exp_scan_id,
                "expected_source_lineage": exp_lineage,
            }

        return {
            "schema": LEGACY_RECOVERY_BASELINE_SCHEMA,
            "cycle_id": boundary.cycle_id,
            "source_publication_sha256": boundary.source_publication_sha256,
            "journal_existed_before_cycle": journal_existed,
            "per_step": per_step,
        }

    @staticmethod
    def _validate_legacy_card_against_boundary(
        card: Mapping[str, Any],
        boundary: CycleBoundaryIdentity,
        symbol: str,
        *,
        step_baseline: Mapping[str, Any] | None,
        error_code: str,
    ) -> None:
        if card.get("symbol") != symbol:
            raise _RecoveryAmbiguityError(
                error_code, f"legacy B2 card {card.get('card_id')} symbol={card.get('symbol')} != {symbol}"
            )
        receipt = card.get("evaluation_receipt")
        if not isinstance(receipt, Mapping):
            raise _RecoveryAmbiguityError(
                error_code, f"legacy B2 card {card.get('card_id')} missing evaluation_receipt"
            )
        if receipt.get("source_publication_sha256") != boundary.source_publication_sha256:
            raise _RecoveryAmbiguityError(
                error_code,
                f"legacy B2 {symbol} card {card.get('card_id')} source_publication_sha256 mismatch",
            )
        if (
            "bar_cutoff_venue_ms" in receipt
            and int(receipt["bar_cutoff_venue_ms"]) != boundary.bar_cutoff_ms
        ):
            raise _RecoveryAmbiguityError(
                error_code,
                f"legacy B2 {symbol} card {card.get('card_id')} bar_cutoff_venue_ms mismatch",
            )
        if "source_origin" in receipt and str(receipt["source_origin"]) != boundary.source_origin:
            raise _RecoveryAmbiguityError(
                error_code,
                f"legacy B2 {symbol} card {card.get('card_id')} source_origin mismatch",
            )
        if "source_lane" in receipt and str(receipt["source_lane"]) != boundary.evidence_lane:
            raise _RecoveryAmbiguityError(
                error_code,
                f"legacy B2 {symbol} card {card.get('card_id')} source_lane mismatch",
            )
        card_eval_ms = int(card["evaluated_ms"])
        if card_eval_ms > boundary.cycle_ms:
            raise _RecoveryAmbiguityError(
                error_code,
                f"legacy B2 {symbol} card {card.get('card_id')} evaluated_ms={card_eval_ms}>{boundary.cycle_ms}",
            )
        if step_baseline is not None:
            exp_card_id = step_baseline.get("expected_card_id")
            exp_eval_ms = step_baseline.get("expected_evaluated_ms")
            exp_receipt_sha = step_baseline.get("expected_receipt_sha256")
            if exp_card_id is not None and str(card["card_id"]) != str(exp_card_id):
                raise _RecoveryAmbiguityError(
                    error_code,
                    f"legacy B2 {symbol} card_id={card['card_id']} != expected={exp_card_id}",
                )
            if exp_eval_ms is not None and card_eval_ms != int(exp_eval_ms):
                raise _RecoveryAmbiguityError(
                    error_code,
                    f"legacy B2 {symbol} evaluated_ms={card_eval_ms} != expected={exp_eval_ms}",
                )
            if exp_receipt_sha is not None and str(b2_digest(dict(receipt))) != str(exp_receipt_sha):
                raise _RecoveryAmbiguityError(
                    error_code,
                    f"legacy B2 {symbol} evaluation_receipt digest mismatch vs baseline",
                )

    def _verify_legacy_b2_prior_receipt_card(
        self,
        boundary: CycleBoundaryIdentity,
        symbol: str,
        *,
        expected_card_id: str,
        step_baseline: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Verify a prior-step receipt's exact durable legacy B2 card directly by card_id."""
        if self._legacy_state_dir is None:
            raise _RecoveryAmbiguityError(
                "RECOVERY_COMMITTED_ROW_MISSING",
                f"legacy state dir missing for {symbol} expected={expected_card_id}",
            )
        jpath = self._legacy_state_dir / "decision.sqlite"
        if not jpath.exists():
            raise _RecoveryAmbiguityError(
                "RECOVERY_COMMITTED_ROW_MISSING",
                f"decision.sqlite missing for {symbol} expected={expected_card_id}",
            )
        try:
            reader = CoreJournalReader(jpath)
            cards = reader.cards(symbol=symbol)
        except Exception as exc:
            raise _RecoveryAmbiguityError("RECOVERY_JOURNAL_INTEGRITY_ERROR", str(exc)) from exc
        found = next((c for c in cards if str(c["card_id"]) == expected_card_id), None)
        if found is None:
            raise _RecoveryAmbiguityError(
                "RECOVERY_COMMITTED_ROW_MISSING",
                f"ELIGIBLE:B2_TREND_SETUP_V1@1:{symbol} expected={expected_card_id}",
            )
        self._validate_legacy_card_against_boundary(
            found,
            boundary,
            symbol,
            step_baseline=step_baseline,
            error_code="RECOVERY_PRIOR_RECEIPT_CARD_MISMATCH",
        )
        return found

    def _discover_legacy_b2_card(
        self,
        boundary: CycleBoundaryIdentity,
        symbol: str,
        *,
        step_baseline: Mapping[str, Any] | None = None,
        other_cycle_claimed_card_ids: frozenset[str] = frozenset(),
    ) -> dict[str, Any] | None:
        """Discover an unreceipted legacy B2 commit ONLY with exact durable proof; otherwise fail closed.

        Never infers current-cycle commit identity solely from source_publication_sha256,
        evaluated_ms <= boundary.cycle_ms, or card uniqueness.
        """
        if self._legacy_state_dir is None:
            if step_baseline is not None and int(step_baseline.get("pre_existing_card_count", 0)) > 0:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_JOURNAL_INTEGRITY_ERROR",
                    f"legacy state dir missing for {symbol} with pre-existing cards",
                )
            return None
        jpath = self._legacy_state_dir / "decision.sqlite"
        if not jpath.exists():
            if step_baseline is not None and int(step_baseline.get("pre_existing_card_count", 0)) > 0:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_JOURNAL_INTEGRITY_ERROR",
                    f"decision.sqlite missing for {symbol} after pre-cycle cards",
                )
            return None
        try:
            reader = CoreJournalReader(jpath)
            cards = reader.cards(symbol=symbol)
        except Exception as exc:
            raise _RecoveryAmbiguityError("RECOVERY_JOURNAL_INTEGRITY_ERROR", str(exc)) from exc

        def _pub_sha(card: Mapping[str, Any]) -> str | None:
            receipt = card.get("evaluation_receipt")
            return str(receipt.get("source_publication_sha256")) if isinstance(receipt, Mapping) and receipt.get("source_publication_sha256") is not None else None

        if step_baseline is not None:
            pre_count = int(step_baseline["pre_existing_card_count"])
            pre_digest = str(step_baseline["pre_existing_cards_digest"])
            pre_latest_as_of = step_baseline.get("pre_existing_latest_as_of")
            pre_expected_present = bool(step_baseline["pre_existing_expected_card_present"])
            pre_same_pub = list(step_baseline.get("pre_existing_same_pub_card_ids") or ())
            exp_card_id = step_baseline.get("expected_card_id")
            exp_eval_ms = step_baseline.get("expected_evaluated_ms")
            exp_receipt_sha = step_baseline.get("expected_receipt_sha256")

            if len(cards) < pre_count:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_JOURNAL_INTEGRITY_ERROR",
                    f"legacy B2 {symbol} card count shrank from {pre_count} to {len(cards)}",
                )
            prefix_ids = [str(c["card_id"]) for c in cards[:pre_count]]
            if canonical_sha256(prefix_ids) != pre_digest:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_JOURNAL_INTEGRITY_ERROR",
                    f"legacy B2 {symbol} pre-cycle card prefix digest mismatch",
                )

            new_cards = cards[pre_count:]
            if len(new_cards) == 0:
                # Zero new cards written to decision.sqlite since CYCLE_STARTED.
                # If a prior-cycle or pre-existing card already shares this publication/card_id,
                # frozen Engine.evaluate is a silent cache hit on that prior card, so we cannot
                # prove commit status or safely rerun -> explicit safe ambiguity halt.
                has_same_pub_or_expected = (
                    pre_expected_present
                    or len(pre_same_pub) > 0
                    or any(
                        _pub_sha(c) == boundary.source_publication_sha256
                        or (exp_card_id is not None and str(c["card_id"]) == str(exp_card_id))
                        for c in cards
                    )
                )
                if has_same_pub_or_expected:
                    raise _RecoveryAmbiguityError(
                        "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS",
                        f"legacy B2 {symbol} prior-cycle/pre-existing card shares publication "
                        f"{boundary.source_publication_sha256[:12]} with no current-cycle step receipt",
                    )
                for card in cards:
                    c_ms = int(card["evaluated_ms"])
                    if c_ms == boundary.cycle_ms or (exp_eval_ms is not None and c_ms >= int(exp_eval_ms)):
                        raise _RecoveryAmbiguityError(
                            "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                            f"legacy B2 {symbol} pre-existing card at {c_ms} conflicts with expected={exp_eval_ms}",
                        )
                return None

            if len(new_cards) > 1:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                    f"multiple ({len(new_cards)}) legacy B2 cards appended for {symbol} since CYCLE_STARTED",
                )

            # Exactly one new card appended strictly AFTER CYCLE_STARTED.
            cand = new_cards[0]
            if pre_expected_present or len(pre_same_pub) > 0:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                    f"legacy B2 {symbol} has both pre-existing and newly appended same-publication cards",
                )
            if str(cand["card_id"]) in other_cycle_claimed_card_ids:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS",
                    f"legacy B2 {symbol} card {cand['card_id']} already claimed by another cycle",
                )
            if exp_card_id is None or exp_eval_ms is None or exp_receipt_sha is None:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_LEGACY_UNPROVEN_CARD_AMBIGUOUS",
                    f"legacy B2 {symbol} missing deterministic expected card identity in baseline",
                )
            if pre_latest_as_of is not None and int(cand["evaluated_ms"]) <= int(pre_latest_as_of):
                raise _RecoveryAmbiguityError(
                    "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                    f"legacy B2 {symbol} new card evaluated_ms={cand['evaluated_ms']} <= prior={pre_latest_as_of}",
                )
            self._validate_legacy_card_against_boundary(
                cand,
                boundary,
                symbol,
                step_baseline=step_baseline,
                error_code="RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
            )
            return cand

        # Fallback when CYCLE_STARTED lacks legacy_recovery_baseline: never silently infer identity
        # solely from source_publication_sha256 + evaluated_ms <= boundary.cycle_ms + uniqueness.
        same_pub: list[dict[str, Any]] = []
        for card in cards:
            pub_sha = _pub_sha(card)
            c_ms = int(card["evaluated_ms"])
            if pub_sha == boundary.source_publication_sha256:
                if c_ms > boundary.cycle_ms:
                    raise _RecoveryAmbiguityError(
                        "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                        f"legacy B2 {symbol} future card evaluated_ms={c_ms}>{boundary.cycle_ms}",
                    )
                same_pub.append(card)
            elif c_ms == boundary.cycle_ms:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                    f"legacy B2 {symbol}@{boundary.cycle_ms} pub_sha mismatch",
                )
        if len(same_pub) > 1:
            raise _RecoveryAmbiguityError(
                "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                f"multiple legacy B2 cards for {symbol} pub={boundary.source_publication_sha256}",
            )
        if len(same_pub) == 1:
            cid = str(same_pub[0]["card_id"])
            if cid in other_cycle_claimed_card_ids:
                raise _RecoveryAmbiguityError(
                    "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS",
                    f"legacy B2 {symbol} card {cid} already claimed by another cycle",
                )
            raise _RecoveryAmbiguityError(
                "RECOVERY_LEGACY_UNPROVEN_CARD_AMBIGUOUS",
                f"legacy B2 {symbol} unreceipted card {cid[:12]} lacks pre-cycle baseline proof",
            )
        return None

    def _discover_v2_card(
        self,
        boundary: CycleBoundaryIdentity,
        entry: CatalogEntry,
        identity: StrategyIdentity,
        symbol: str,
    ) -> tuple[dict[str, Any] | None, Path]:
        jpath = strategy_journal_path(self._shadow_root, identity, lane="ELIGIBLE")
        if not jpath.exists():
            return None, jpath
        try:
            reader = StrategyJournalV2Reader(jpath)
            cards = reader.cards(symbol=symbol)
        except JournalV2Error as exc:
            raise _RecoveryAmbiguityError("RECOVERY_JOURNAL_INTEGRITY_ERROR", str(exc)) from exc
        for card in cards:
            if int(card["evaluated_ms"]) == boundary.cycle_ms:
                if (
                    card.get("generation_id") == boundary.generation_id
                    and card.get("evidence_sha256") == boundary.source_publication_sha256
                    and card.get("strategy_id") == entry.spec.strategy_id
                    and card.get("strategy_version") == entry.spec.version
                    and card.get("spec_sha256") == entry.spec.spec_sha256
                ):
                    return card, jpath
                raise _RecoveryAmbiguityError(
                    "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT",
                    f"v2 {entry.spec.strategy_id} {symbol}@{boundary.cycle_ms} digest mismatch",
                )
        return None, jpath

    def reconcile_cycle(
        self,
        cycle_id: str | None = None,
        *,
        expected_recovery_identity: RecoveryIdentity | Mapping[str, Any] | None = None,
        expected_recovery_identity_id: str | None = None,
        expected_selection_digest: str | None = None,
        expected_approval_digest: str | None = None,
        original_generation: SharedMarketGeneration | None = None,
        now_utc: datetime | None = None,
        before_commit_hooks: Mapping[tuple[str, str, str], Callable[[], None]] | None = None,
        receipt_before_commit_hooks: Mapping[tuple[str, str], Callable[[], None]] | None = None,
    ) -> CycleResult:
        """Deterministically reconcile an incomplete/crashed/partial-halted cycle after restart."""
        if self._readonly_verifier:
            raise RuntimeExecutionError(
                "READONLY_VERIFIER_WRITE_FORBIDDEN",
                "read-only verifier cannot reconcile or mutate state",
            )
        with self._acquire_writer_locks(create_dirs=False):
            return self._reconcile_cycle_locked(
                cycle_id,
                expected_recovery_identity=expected_recovery_identity,
                expected_recovery_identity_id=expected_recovery_identity_id,
                expected_selection_digest=expected_selection_digest,
                expected_approval_digest=expected_approval_digest,
                original_generation=original_generation,
                now_utc=now_utc,
                before_commit_hooks=before_commit_hooks,
                receipt_before_commit_hooks=receipt_before_commit_hooks,
            )

    def _reconcile_cycle_locked(
        self,
        cycle_id: str | None = None,
        *,
        expected_recovery_identity: RecoveryIdentity | Mapping[str, Any] | None = None,
        expected_recovery_identity_id: str | None = None,
        expected_selection_digest: str | None = None,
        expected_approval_digest: str | None = None,
        original_generation: SharedMarketGeneration | None = None,
        now_utc: datetime | None = None,
        before_commit_hooks: Mapping[tuple[str, str, str], Callable[[], None]] | None = None,
        receipt_before_commit_hooks: Mapping[tuple[str, str], Callable[[], None]] | None = None,
    ) -> CycleResult:
        hooks = before_commit_hooks or {}
        rhooks = receipt_before_commit_hooks or {}
        reader = self._read_receipt_store_if_exists()
        if reader is None:
            raise RuntimeExecutionError("NO_INCOMPLETE_CYCLE_TO_RECONCILE", "receipt store absent")
        target = (
            reader.latest_for_cycle(cycle_id)
            if cycle_id is not None
            else reader.latest_unresolved_cycle()
        )
        if target is None:
            raise RuntimeExecutionError(
                "NO_INCOMPLETE_CYCLE_TO_RECONCILE",
                f"cycle_id={cycle_id}",
            )

        boundary_dict = target["boundary_identity"]
        try:
            boundary = cycle_boundary_from_dict(boundary_dict)
            persisted_recovery = recovery_identity_from_dict(target["recovery_identity"])
            recomputed_persisted = build_recovery_identity(
                boundary,
                completed_steps=target.get("completed_steps", ()),
                pending_steps=target.get("pending_steps", ()),
            )
            if persisted_recovery != recomputed_persisted:
                raise SelectionError("RECOVERY_PARTIAL_RECORD_TAMPERED")
        except (SelectionError, KeyError, TypeError) as exc:
            raise RuntimeExecutionError("RECOVERY_PARTIAL_RECORD_TAMPERED", str(exc)) from exc

        # Already completed -> verify Final Publication Approval Guard AND any presented recovery identity!
        if target["status"] in TERMINAL_COMPLETED_CYCLE_STATUSES:
            pub_guard_repeat = self._selection_manager.verify_final_publication_approval(
                boundary, now_utc=now_utc
            )
            if not pub_guard_repeat.approved:
                raise SelectionError(
                    pub_guard_repeat.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                    pub_guard_repeat.error_detail or "",
                )
            if expected_selection_digest is not None and not hmac.compare_digest(
                expected_selection_digest, boundary.selection_canonical_sha256
            ):
                raise SelectionError("RECOVERY_IDENTITY_SELECTION_MISMATCH")
            if expected_approval_digest is not None and (
                boundary.approval_raw_sha256 is None
                or not hmac.compare_digest(expected_approval_digest, boundary.approval_raw_sha256)
            ):
                raise SelectionError("RECOVERY_IDENTITY_APPROVAL_MISMATCH")
            recon_detail_prev = target.get("reconciliation_detail") or {}
            resumed_from_raw = (
                recon_detail_prev.get("resumed_from_recovery_identity")
                if isinstance(recon_detail_prev, Mapping)
                else None
            )
            valid_identities: list[RecoveryIdentity] = [persisted_recovery]
            if isinstance(resumed_from_raw, Mapping):
                valid_identities.append(recovery_identity_from_dict(resumed_from_raw))
            if expected_recovery_identity is not None:
                presented_ri = (
                    expected_recovery_identity
                    if isinstance(expected_recovery_identity, RecoveryIdentity)
                    else recovery_identity_from_dict(expected_recovery_identity)
                )
                matched_any = False
                last_err: SelectionError | None = None
                for cand in valid_identities:
                    try:
                        verify_recovery_identity_match(cand, presented_ri)
                        matched_any = True
                        break
                    except SelectionError as err:
                        last_err = err
                if not matched_any:
                    raise (last_err or SelectionError("RECOVERY_IDENTITY_MISMATCH"))
            if expected_recovery_identity_id is not None and not any(
                hmac.compare_digest(expected_recovery_identity_id, cand.recovery_identity_id)
                for cand in valid_identities
            ):
                raise SelectionError("RECOVERY_IDENTITY_MISMATCH")
            return _cycle_result_from_receipt(
                target,
                receipt_path=reader.path,
                acquisition_calls=0,
                reconciled_from_restart=True,
            )
        if target["status"] == "CYCLE_ABORTED_PRE_COMMIT":
            return _cycle_result_from_receipt(
                target,
                receipt_path=reader.path,
                acquisition_calls=0,
                reconciled_from_restart=True,
            )

        receipt_store = self._open_receipt_store(create=False)

        # Map any previously recorded completed steps for THIS cycle, cards claimed by OTHER cycles,
        # and the hash-chained pre-cycle legacy B2 baseline recorded in CYCLE_STARTED (if present).
        all_receipt_events = reader.events()
        prior_step_map: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        other_cycle_claimed_ids_set: set[str] = set()
        legacy_baseline_per_step: dict[str, Mapping[str, Any]] = {}
        for ev in all_receipt_events:
            if ev["cycle_id"] == boundary.cycle_id:
                for s in ev.get("completed_steps", ()):
                    prior_step_map[(s["lane"], s["strategy_id"], s["strategy_version"], s["symbol"])] = dict(s)
                if ev.get("status") == "CYCLE_STARTED":
                    rdet = ev.get("reconciliation_detail")
                    raw_base = (
                        rdet.get("legacy_recovery_baseline")
                        if isinstance(rdet, Mapping)
                        else None
                    )
                    if raw_base is not None:
                        if (
                            not isinstance(raw_base, Mapping)
                            or raw_base.get("schema") != LEGACY_RECOVERY_BASELINE_SCHEMA
                            or raw_base.get("cycle_id") != boundary.cycle_id
                            or raw_base.get("source_publication_sha256")
                            != boundary.source_publication_sha256
                            or not isinstance(raw_base.get("per_step"), Mapping)
                        ):
                            raise RuntimeExecutionError(
                                "RECOVERY_PARTIAL_RECORD_TAMPERED",
                                "invalid legacy_recovery_baseline in CYCLE_STARTED",
                            )
                        legacy_baseline_per_step = {
                            str(k): v
                            for k, v in raw_base["per_step"].items()
                            if isinstance(v, Mapping)
                        }
            else:
                for cid in ev.get("committed_card_ids", ()):
                    if cid is not None:
                        other_cycle_claimed_ids_set.add(str(cid))
                for s in ev.get("completed_steps", ()):
                    if s.get("card_id") is not None:
                        other_cycle_claimed_ids_set.add(str(s["card_id"]))
        other_cycle_claimed_card_ids = frozenset(other_cycle_claimed_ids_set)

        def _halt_recovery(
            *,
            completed: list[dict[str, Any]],
            pending: list[dict[str, Any]],
            committed_ids: list[str],
            halt_classification: str,
            halt_error_code: str,
            halt_error_detail: str,
            deferred_next: dict[str, Any] | None = None,
            recon_detail: dict[str, Any] | None = None,
        ) -> CycleResult:
            dedup_committed = tuple(dict.fromkeys(committed_ids))
            halted = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_RECOVERY_HALTED",
                completed_steps=completed,
                pending_steps=pending,
                committed_card_ids=dedup_committed,
                production_card_ids=(),
                publication_suppressed=True,
                logical_publication_id=None,
                halt_classification=halt_classification,
                halt_error_code=halt_error_code,
                halt_error_detail=halt_error_detail,
                deferred_next_generation=deferred_next,
                reconciliation_detail=recon_detail,
                before_commit=rhooks.get(("CYCLE_RECOVERY_HALTED", "*")),
            )
            return _cycle_result_from_receipt(
                halted,
                receipt_path=receipt_store.path,
                acquisition_calls=0,
                reconciled_from_restart=True,
            )

        # 1. Verify retained catalog entries for every strategy pinned in boundary.
        resolved_entries: dict[tuple[str, str, str], CatalogEntry] = {}
        ident_lookup: dict[tuple[str, str, str], Mapping[str, Any]] = {}
        try:
            e_ident = boundary.eligible_identity
            e_entry = self._catalog.resolve_for_replay(
                strategy_id=str(e_ident["strategy_id"]),
                version=str(e_ident["strategy_version"]),
                spec_sha256=str(e_ident["spec_sha256"]),
                code_sha256=str(e_ident["code_sha256"]),
            )
            resolved_entries[("ELIGIBLE", e_entry.spec.strategy_id, e_entry.spec.version)] = e_entry
            ident_lookup[("ELIGIBLE", e_entry.spec.strategy_id, e_entry.spec.version)] = e_ident
            for d_ident in boundary.drain_identities:
                if d_ident.get("lane") != "ELIGIBLE":
                    continue
                d_entry = self._catalog.resolve_for_replay(
                    strategy_id=str(d_ident["strategy_id"]),
                    version=str(d_ident["strategy_version"]),
                    spec_sha256=str(d_ident["spec_sha256"]),
                    code_sha256=str(d_ident["code_sha256"]),
                )
                resolved_entries[("DRAIN_ELIGIBLE", d_entry.spec.strategy_id, d_entry.spec.version)] = d_entry
                ident_lookup[("DRAIN_ELIGIBLE", d_entry.spec.strategy_id, d_entry.spec.version)] = d_ident
        except StrategyContractError as exc:
            return _halt_recovery(
                completed=list(target.get("completed_steps", ())),
                pending=list(target.get("pending_steps", ())),
                committed_ids=list(target.get("committed_card_ids", ())),
                halt_classification="RECOVERY_BLOCKED",
                halt_error_code="RECOVERY_STRATEGY_VERSION_UNAVAILABLE",
                halt_error_detail=str(exc),
                recon_detail={"stage": "catalog_resolution"},
            )

        # 2. Discover exact committed vs pending steps directly from durable journals on disk.
        completed_steps: list[dict[str, Any]] = []
        pending_steps_tuples: list[tuple[str, str, str, str]] = []
        committed_card_ids: list[str] = []
        production_card_ids: list[str] = []
        draining_eligible_occupied: set[str] = set()
        reconciled_from_disk_steps: list[str] = []

        step_idx = 0
        try:
            for step_idx, step in enumerate(boundary.planned_steps):
                lane, sid, ver, sym = step
                entry = resolved_entries[(lane, sid, ver)]
                prior_rec = prior_step_map.get(step)
                obs_mode = "DRAIN_ONLY" if lane == "DRAIN_ELIGIBLE" else "ELIGIBLE"
                strat_ident = entry.spec.identity(obs_mode)
                step_baseline = legacy_baseline_per_step.get(_legacy_step_key(lane, sid, ver, sym))
                disk_card: dict[str, Any] | None = None
                if entry.is_legacy_b2:
                    disk_jpath = (
                        str(self._legacy_state_dir / "decision.sqlite")
                        if self._legacy_state_dir is not None
                        else None
                    )
                    if prior_rec is not None and prior_rec.get("card_id") is not None:
                        disk_card = self._verify_legacy_b2_prior_receipt_card(
                            boundary,
                            sym,
                            expected_card_id=str(prior_rec["card_id"]),
                            step_baseline=step_baseline,
                        )
                    elif prior_rec is None:
                        disk_card = self._discover_legacy_b2_card(
                            boundary,
                            sym,
                            step_baseline=step_baseline,
                            other_cycle_claimed_card_ids=other_cycle_claimed_card_ids,
                        )
                else:
                    disk_card, v2_path = self._discover_v2_card(boundary, entry, strat_ident, sym)
                    disk_jpath = str(v2_path)

                if prior_rec is not None and prior_rec.get("card_id") is not None:
                    # Previously recorded receipt claims a committed card -> verify it still exists on disk!
                    if disk_card is None or str(disk_card["card_id"]) != str(prior_rec["card_id"]):
                        raise _RecoveryAmbiguityError(
                            "RECOVERY_COMMITTED_ROW_MISSING",
                            f"{lane}:{sid}@{ver}:{sym} expected={prior_rec['card_id']}",
                        )
                    completed_steps.append(prior_rec)
                    committed_card_ids.append(str(prior_rec["card_id"]))
                    if lane == "ELIGIBLE":
                        production_card_ids.append(str(prior_rec["card_id"]))
                    if lane == "DRAIN_ELIGIBLE" and prior_rec.get("occupied_symbol_for_cycle"):
                        draining_eligible_occupied.add(sym)
                elif disk_card is not None:
                    # Crash happened AFTER legacy/V2 commit and BEFORE V2 STEP_COMMITTED receipt!
                    reconciled_from_disk_steps.append(f"{lane}:{sid}@{ver}:{sym}")
                    if lane == "DRAIN_ELIGIBLE":
                        still_active = disk_card.get("episode_state") in ACTIVE_EPISODE_STATES
                        step_rec = {
                            "lane": "DRAIN_ELIGIBLE",
                            "strategy_id": sid,
                            "strategy_version": ver,
                            "spec_sha256": entry.spec.spec_sha256,
                            "code_sha256": entry.spec.code_sha256,
                            "symbol": sym,
                            "status": "DRAINING_ACTIVE" if still_active else "DRAINED_TERMINAL",
                            "card_id": str(disk_card["card_id"]),
                            "episode_id": disk_card.get("episode_id"),
                            "episode_state": disk_card.get("episode_state"),
                            "journal_path": disk_jpath,
                            "is_legacy_b2": entry.is_legacy_b2,
                            "occupied_symbol_for_cycle": True,
                            "reason": (disk_card.get("reasons") or [None])[0],
                        }
                        draining_eligible_occupied.add(sym)
                    else:
                        step_rec = {
                            "lane": "ELIGIBLE",
                            "strategy_id": sid,
                            "strategy_version": ver,
                            "spec_sha256": entry.spec.spec_sha256,
                            "code_sha256": entry.spec.code_sha256,
                            "symbol": sym,
                            "status": str(disk_card["market_status"]),
                            "card_id": str(disk_card["card_id"]),
                            "episode_id": disk_card.get("episode_id"),
                            "episode_state": disk_card.get("episode_state"),
                            "journal_path": disk_jpath,
                            "is_legacy_b2": entry.is_legacy_b2,
                            "occupied_symbol_for_cycle": False,
                            "reason": (disk_card.get("reasons") or [None])[0],
                        }
                        production_card_ids.append(str(disk_card["card_id"]))
                    completed_steps.append(step_rec)
                    committed_card_ids.append(str(disk_card["card_id"]))
                elif prior_rec is not None and prior_rec.get("card_id") is None:
                    # Prior non-writing deterministic outcome (e.g. DRAINED_NO_ACTIVE_EPISODE / DEFERRED).
                    completed_steps.append(prior_rec)
                    if lane == "DRAIN_ELIGIBLE" and prior_rec.get("occupied_symbol_for_cycle"):
                        draining_eligible_occupied.add(sym)
                else:
                    pending_steps_tuples.append(step)
        except _RecoveryAmbiguityError as exc:
            unfinished = (*pending_steps_tuples, *boundary.planned_steps[step_idx:])
            return _halt_recovery(
                completed=completed_steps,
                pending=[_pending_step_dict(*s) for s in unfinished],
                committed_ids=committed_card_ids,
                halt_classification="RECOVERY_AMBIGUOUS_STATE",
                halt_error_code=exc.code,
                halt_error_detail=exc.detail,
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )

        remaining_pending = [_pending_step_dict(*s) for s in pending_steps_tuples]

        # 2b. Compute exact disk RecoveryIdentity and enforce strict partial-halt / presented identity binding.
        disk_recovery = build_recovery_identity(
            boundary,
            completed_steps=completed_steps,
            pending_steps=remaining_pending,
        )
        if (
            target["status"]
            in {"CYCLE_PARTIAL_HALTED", "CYCLE_PUBLICATION_BLOCKED", "CYCLE_RECOVERY_HALTED"}
            and not hmac.compare_digest(
                disk_recovery.committed_symbol_set_digest,
                persisted_recovery.committed_symbol_set_digest,
            )
        ):
            return _halt_recovery(
                completed=completed_steps,
                pending=remaining_pending,
                committed_ids=committed_card_ids,
                halt_classification="RECOVERY_AMBIGUOUS_STATE",
                halt_error_code="RECOVERY_COMMITTED_SET_DRIFT_VS_RECEIPT",
                halt_error_detail=(
                    f"disk={disk_recovery.committed_symbol_set_digest[:12]} "
                    f"receipt={persisted_recovery.committed_symbol_set_digest[:12]}"
                ),
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )

        if expected_selection_digest is not None and not hmac.compare_digest(
            expected_selection_digest, boundary.selection_canonical_sha256
        ):
            return _halt_recovery(
                completed=completed_steps,
                pending=remaining_pending,
                committed_ids=committed_card_ids,
                halt_classification="RECOVERY_IDENTITY_MISMATCH",
                halt_error_code="RECOVERY_IDENTITY_SELECTION_MISMATCH",
                halt_error_detail="presented expected_selection_digest does not match boundary",
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )
        if expected_approval_digest is not None and (
            boundary.approval_raw_sha256 is None
            or not hmac.compare_digest(expected_approval_digest, boundary.approval_raw_sha256)
        ):
            return _halt_recovery(
                completed=completed_steps,
                pending=remaining_pending,
                committed_ids=committed_card_ids,
                halt_classification="RECOVERY_IDENTITY_MISMATCH",
                halt_error_code="RECOVERY_IDENTITY_APPROVAL_MISMATCH",
                halt_error_detail="presented expected_approval_digest does not match boundary",
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )
        if expected_recovery_identity is not None:
            try:
                presented_ri = (
                    expected_recovery_identity
                    if isinstance(expected_recovery_identity, RecoveryIdentity)
                    else recovery_identity_from_dict(expected_recovery_identity)
                )
                verify_recovery_identity_match(disk_recovery, presented_ri)
            except SelectionError as exc:
                return _halt_recovery(
                    completed=completed_steps,
                    pending=remaining_pending,
                    committed_ids=committed_card_ids,
                    halt_classification="RECOVERY_IDENTITY_MISMATCH",
                    halt_error_code=exc.code,
                    halt_error_detail=exc.detail,
                    recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                )
        if expected_recovery_identity_id is not None and not hmac.compare_digest(
            expected_recovery_identity_id, disk_recovery.recovery_identity_id
        ):
            return _halt_recovery(
                completed=completed_steps,
                pending=remaining_pending,
                committed_ids=committed_card_ids,
                halt_classification="RECOVERY_IDENTITY_MISMATCH",
                halt_error_code="RECOVERY_IDENTITY_MISMATCH",
                halt_error_detail="presented expected_recovery_identity_id does not match disk recovery identity",
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )

        # 3. Verify mid-cycle guard against original immutable boundary before completing/resuming.
        deferred_next_gen: dict[str, Any] | None = (
            dict(target["deferred_next_generation"])
            if target.get("deferred_next_generation") is not None
            else None
        )

        def _check_boundary_guard() -> MidCycleGuardVerdict:
            nonlocal deferred_next_gen
            verdict = self._selection_manager.inspect_mid_cycle_state_for_boundary(
                boundary, now_utc=now_utc
            )
            if verdict.classification == "NEXT_GENERATION_PENDING":
                deferred_next_gen = {
                    "selection_id": verdict.detected_selection_id,
                    "generation": verdict.detected_generation,
                    "selection_canonical_sha256": verdict.detected_selection_canonical_sha256,
                    "approval_id": verdict.detected_approval_id,
                }
            return verdict

        guard_verdict = _check_boundary_guard()
        if guard_verdict.halt_required:
            return _halt_recovery(
                completed=completed_steps,
                pending=remaining_pending,
                committed_ids=committed_card_ids,
                halt_classification=guard_verdict.classification,
                halt_error_code=guard_verdict.error_code or "SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                halt_error_detail=guard_verdict.error_detail or "",
                deferred_next=deferred_next_gen,
                recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
            )

        # 4. If pending steps remain, require exact original SharedMarketGeneration (or safe halt!).
        gen: SharedMarketGeneration | None = original_generation
        acq_calls = 0
        if pending_steps_tuples:
            if gen is None:
                all_syms = tuple(sorted({s[3] for s in boundary.planned_steps}))
                try:
                    gen = self._input_provider.acquire(cycle_ms=boundary.cycle_ms, symbols=all_syms)
                    acq_calls = gen.acquisition_calls
                except Exception as exc:  # noqa: BLE001 — fail closed when original generation unavailable
                    return _halt_recovery(
                        completed=completed_steps,
                        pending=remaining_pending,
                        committed_ids=committed_card_ids,
                        halt_classification="RECOVERY_GENERATION_UNAVAILABLE",
                        halt_error_code="RECOVERY_ORIGINAL_GENERATION_UNAVAILABLE",
                        halt_error_detail=_bounded_error_text(exc),
                        deferred_next=deferred_next_gen,
                        recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                    )
            if (
                gen.generation_id != boundary.generation_id
                or gen.cycle_ms != boundary.cycle_ms
                or gen.bar_cutoff_ms != boundary.bar_cutoff_ms
                or gen.source_publication_sha256 != boundary.source_publication_sha256
                or gen.evidence_lane != boundary.evidence_lane
                or gen.source_origin != boundary.source_origin
            ):
                return _halt_recovery(
                    completed=completed_steps,
                    pending=remaining_pending,
                    committed_ids=committed_card_ids,
                    halt_classification="RECOVERY_GENERATION_MISMATCH",
                    halt_error_code="RECOVERY_GENERATION_DIGEST_MISMATCH",
                    halt_error_detail=(
                        f"expected gen={boundary.generation_id[:12]} got={gen.generation_id[:12]}"
                    ),
                    deferred_next=deferred_next_gen,
                    recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                )

            # Enforce S9-F01 guard during recovery too.
            if (
                boundary.approval_raw_sha256 is None
                and not boundary.is_default_fallback
                and gen.evidence_lane != "SYNTHETIC_QA_ONLY"
            ):
                return _halt_recovery(
                    completed=completed_steps,
                    pending=remaining_pending,
                    committed_ids=committed_card_ids,
                    halt_classification="UNAUTHORIZED_STORAGE_DRIFT",
                    halt_error_code="UNAPPROVED_SELECTION_GENUINE_FORBIDDEN",
                    halt_error_detail=gen.evidence_lane,
                    deferred_next=deferred_next_gen,
                    recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                )

            def _guarded_recovery_hook(user_hook: Callable[[], None] | None) -> Callable[[], None]:
                def _guard() -> None:
                    if user_hook is not None:
                        user_hook()
                    v = _check_boundary_guard()
                    if v.halt_required:
                        raise _MidCycleHaltSignal(v)

                return _guard

            # Resume ONLY pending steps in exact original order.
            for step in pending_steps_tuples:
                lane, sid, ver, sym = step
                v = _check_boundary_guard()
                if v.halt_required:
                    halted_r = receipt_store.append_event(
                        boundary_dict=boundary_dict,
                        status="CYCLE_PARTIAL_HALTED",
                        completed_steps=completed_steps,
                        pending_steps=remaining_pending,
                        committed_card_ids=committed_card_ids,
                        production_card_ids=(),
                        publication_suppressed=True,
                        logical_publication_id=None,
                        halt_classification=v.classification,
                        halt_error_code=v.error_code,
                        halt_error_detail=v.error_detail,
                        deferred_next_generation=deferred_next_gen,
                        reconciliation_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                        before_commit=rhooks.get(("CYCLE_PARTIAL_HALTED", "*")),
                    )
                    return _cycle_result_from_receipt(
                        halted_r,
                        receipt_path=receipt_store.path,
                        acquisition_calls=acq_calls,
                        reconciled_from_restart=True,
                    )

                entry = resolved_entries[(lane, sid, ver)]
                hook = hooks.get((sid, ver, sym))
                guarded = _guarded_recovery_hook(hook)
                try:
                    if lane == "DRAIN_ELIGIBLE":
                        slot_ident = ident_lookup[(lane, sid, ver)]
                        d_slot = SelectionSlot(
                            identity=entry.spec.identity("DRAIN_ONLY"),
                            symbols=tuple(slot_ident["symbols"]),
                            lane="ELIGIBLE",
                        )
                        d_out = self._run_eligible_drain_symbol(
                            entry, d_slot, gen, sym, before_commit=guarded
                        )
                        if d_out.occupied_symbol_for_cycle:
                            draining_eligible_occupied.add(sym)
                        step_rec = _completed_step_from_drain(entry, d_out)
                        if d_out.card_id is not None:
                            committed_card_ids.append(d_out.card_id)
                    else:
                        if (
                            boundary.conflict_policy == "EXCLUSIVE_PER_SYMBOL"
                            and sym in draining_eligible_occupied
                        ):
                            e_out = EligibleOutcome(
                                strategy_id=sid,
                                strategy_version=ver,
                                spec_sha256=entry.spec.spec_sha256,
                                symbol=sym,
                                status="DEFERRED_BY_DRAINING_EPISODE",
                                card_id=None,
                                episode_id=None,
                                episode_state=None,
                                journal_path=None,
                                is_legacy_b2=entry.is_legacy_b2,
                                reason="EXCLUSIVE_PER_SYMBOL_DRAIN_ACTIVE",
                            )
                        elif entry.is_legacy_b2:
                            e_out = self._run_legacy_b2_eligible(
                                entry, gen, sym, before_commit=guarded
                            )
                        else:
                            slot_ident = ident_lookup[(lane, sid, ver)]
                            e_slot_obj = SelectionSlot(
                                identity=entry.spec.identity("ELIGIBLE"),
                                symbols=tuple(slot_ident["symbols"]),
                                lane="ELIGIBLE",
                            )
                            e_out = self._run_synthetic_v2_eligible(
                                entry, e_slot_obj, gen, sym, before_commit=guarded
                            )
                        step_rec = _completed_step_from_eligible(entry, e_out)
                        if e_out.card_id is not None:
                            committed_card_ids.append(e_out.card_id)
                            production_card_ids.append(e_out.card_id)
                except _MidCycleHaltSignal as sig:
                    halted_r = receipt_store.append_event(
                        boundary_dict=boundary_dict,
                        status="CYCLE_PARTIAL_HALTED",
                        completed_steps=completed_steps,
                        pending_steps=remaining_pending,
                        committed_card_ids=committed_card_ids,
                        production_card_ids=(),
                        publication_suppressed=True,
                        logical_publication_id=None,
                        halt_classification=sig.verdict.classification,
                        halt_error_code=sig.verdict.error_code,
                        halt_error_detail=sig.verdict.error_detail,
                        deferred_next_generation=deferred_next_gen,
                        reconciliation_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                        before_commit=rhooks.get(("CYCLE_PARTIAL_HALTED", "*")),
                    )
                    return _cycle_result_from_receipt(
                        halted_r,
                        receipt_path=receipt_store.path,
                        acquisition_calls=acq_calls,
                        reconciled_from_restart=True,
                    )
                except Exception as exc:  # noqa: BLE001 — preserve prior commits and halt safely
                    return _halt_recovery(
                        completed=completed_steps,
                        pending=remaining_pending,
                        committed_ids=committed_card_ids,
                        halt_classification="TRANSIENT_FAILURE",
                        halt_error_code=str(getattr(exc, "code", type(exc).__name__)),
                        halt_error_detail=_bounded_error_text(exc),
                        deferred_next=deferred_next_gen,
                        recon_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                    )

                completed_steps.append(step_rec)
                remaining_pending.pop(0)
                receipt_store.append_event(
                    boundary_dict=boundary_dict,
                    status="STEP_COMMITTED",
                    completed_steps=completed_steps,
                    pending_steps=remaining_pending,
                    committed_card_ids=committed_card_ids,
                    production_card_ids=(),
                    publication_suppressed=True,
                    logical_publication_id=None,
                    deferred_next_generation=deferred_next_gen,
                    reconciliation_detail={"reconciled_from_disk_steps": reconciled_from_disk_steps},
                    before_commit=rhooks.get(("STEP_COMMITTED", sym)),
                )

        # 5. Isolated shadow lane (only if matched original_generation is present; fault-isolated).
        shadow_summaries: list[dict[str, Any]] = []
        if gen is not None and gen.generation_id == boundary.generation_id:
            for s_ident in boundary.shadow_identities:
                try:
                    s_entry = self._catalog.resolve_for_replay(
                        strategy_id=str(s_ident["strategy_id"]),
                        version=str(s_ident["strategy_version"]),
                        spec_sha256=str(s_ident["spec_sha256"]),
                        code_sha256=str(s_ident["code_sha256"]),
                    )
                except StrategyContractError:
                    continue
                s_slot = SelectionSlot(
                    identity=s_entry.spec.identity("SHADOW_OBSERVATION"),
                    symbols=tuple(s_ident["symbols"]),
                    lane="SHADOW",
                )
                for sym in s_slot.symbols:
                    if sym in gen.symbols:
                        s_out = self._run_shadow_isolated(s_entry, s_slot, gen, sym)
                        shadow_summaries.append(_shadow_summary_dict(s_out))

        dedup_prod_ids = tuple(dict.fromkeys(production_card_ids))
        dedup_committed_ids = tuple(dict.fromkeys(committed_card_ids))

        # 6. Explicit fail-closed Final Publication Approval Guard BEFORE and INSIDE recovery publication!
        rec_pub_guard = self._selection_manager.verify_final_publication_approval(
            boundary, now_utc=now_utc
        )
        if rec_pub_guard.deferred_next_generation is not None:
            deferred_next_gen = dict(rec_pub_guard.deferred_next_generation)

        recon_meta = {
            "reconciled_from_disk_steps": reconciled_from_disk_steps,
            "resumed_pending_count": len(pending_steps_tuples),
            "resumed_from_recovery_identity_id": disk_recovery.recovery_identity_id,
            "resumed_from_recovery_identity": disk_recovery.to_canonical_dict(),
            "persisted_prior_recovery_identity_id": persisted_recovery.recovery_identity_id,
        }

        def _record_recovery_pub_blocked(
            denied_verdict: FinalPublicationApprovalVerdict,
        ) -> CycleResult:
            blocked_r = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_PUBLICATION_BLOCKED",
                completed_steps=completed_steps,
                pending_steps=(),
                committed_card_ids=dedup_committed_ids,
                production_card_ids=(),
                publication_suppressed=True,
                logical_publication_id=None,
                halt_classification=denied_verdict.classification,
                halt_error_code=denied_verdict.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                halt_error_detail=denied_verdict.error_detail,
                deferred_next_generation=deferred_next_gen,
                shadow_outcomes=shadow_summaries,
                reconciliation_detail=recon_meta,
                final_publication_approval=denied_verdict.to_canonical_dict(),
                before_commit=rhooks.get(("CYCLE_PUBLICATION_BLOCKED", "*")),
            )
            return _cycle_result_from_receipt(
                blocked_r,
                receipt_path=receipt_store.path,
                acquisition_calls=acq_calls,
                reconciled_from_restart=True,
            )

        if not rec_pub_guard.approved:
            return _record_recovery_pub_blocked(rec_pub_guard)

        user_rec_pub_hook = rhooks.get(("CYCLE_RECOVERED_COMPLETED", "*"))

        def _guarded_recovery_publish_commit() -> None:
            if user_rec_pub_hook is not None:
                user_rec_pub_hook()
            tx_verdict = self._selection_manager.verify_final_publication_approval(
                boundary, now_utc=now_utc
            )
            if not tx_verdict.approved:
                raise _FinalPublicationBlockedError(tx_verdict)

        logical_pub_id = compute_cycle_logical_publication_id(boundary.cycle_id, dedup_prod_ids)
        try:
            recovered_receipt = receipt_store.append_event(
                boundary_dict=boundary_dict,
                status="CYCLE_RECOVERED_COMPLETED",
                completed_steps=completed_steps,
                pending_steps=(),
                committed_card_ids=dedup_committed_ids,
                production_card_ids=dedup_prod_ids,
                publication_suppressed=False,
                logical_publication_id=logical_pub_id,
                deferred_next_generation=deferred_next_gen,
                shadow_outcomes=shadow_summaries,
                reconciliation_detail=recon_meta,
                final_publication_approval=rec_pub_guard.to_canonical_dict(),
                before_commit=_guarded_recovery_publish_commit,
            )
        except _FinalPublicationBlockedError as exc:
            return _record_recovery_pub_blocked(exc.verdict)

        return _cycle_result_from_receipt(
            recovered_receipt,
            receipt_path=receipt_store.path,
            acquisition_calls=acq_calls,
            reconciled_from_restart=True,
        )

    def _run_legacy_b2_eligible(
        self,
        entry: CatalogEntry,
        generation: SharedMarketGeneration,
        symbol: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> EligibleOutcome:
        adapter_obj = LegacyB2Adapter(entry.spec)
        journal = self._open_legacy_journal()
        shared_adapter = SharedGenerationSnapshotAdapter(generation)
        snap = generation.symbols.get(symbol)
        scan = (
            snap.legacy_market.source.get("source_scan_id")
            if snap is not None and snap.legacy_market is not None
            else None
        )
        card = adapter_obj.evaluate_legacy(
            symbol,
            adapter=shared_adapter,
            journal=journal,
            scan=scan,
            as_of_ms=None if scan is not None else generation.cycle_ms,
            before_commit=before_commit,
        )
        return EligibleOutcome(
            strategy_id=entry.spec.strategy_id,
            strategy_version=entry.spec.version,
            spec_sha256=entry.spec.spec_sha256,
            symbol=symbol,
            status=str(card["market_status"]),
            card_id=str(card["card_id"]),
            episode_id=card.get("episode_id"),
            episode_state=card.get("episode_state"),
            journal_path=str(journal.path),
            is_legacy_b2=True,
            reason=(card.get("reasons") or [None])[0],
            card=freeze_value(card),
        )

    def _run_synthetic_v2_eligible(
        self,
        entry: CatalogEntry,
        slot: SelectionSlot,
        generation: SharedMarketGeneration,
        symbol: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> EligibleOutcome:
        require_contract(
            self._catalog.allow_synthetic_eligible_for_offline_test and entry.is_synthetic_fixture,
            "NON_B2_ELIGIBLE_FORBIDDEN",
        )
        require_contract(
            generation.evidence_lane == "SYNTHETIC_QA_ONLY",
            "SYNTHETIC_ELIGIBLE_GENUINE_FORBIDDEN",
            generation.evidence_lane,
        )
        journal = self._open_v2_journal(entry, slot.identity, lane="ELIGIBLE", create=True)
        prior = journal.active_card(symbol, before_ms=generation.cycle_ms)
        eval_input, block_reason = slice_for_strategy(
            generation, entry.spec, symbol, prior_card=prior, drain_only=False
        )
        if eval_input is None:
            return EligibleOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                symbol=symbol,
                status="SKIPPED_OFF_SCHEDULE" if block_reason == "SKIPPED_OFF_SCHEDULE" else "DATA_BLOCKED",
                card_id=None,
                episode_id=prior.get("episode_id") if prior else None,
                episode_state=prior.get("episode_state") if prior else None,
                journal_path=str(journal.path),
                is_legacy_b2=False,
                reason=block_reason,
            )
        strategy = entry.instantiate()
        output = strategy.evaluate_cycle(eval_input)
        card = journal.publish_evaluation(
            identity=slot.identity,
            eval_input=eval_input,
            output=output,
            before_commit=before_commit,
        )
        return EligibleOutcome(
            strategy_id=slot.identity.strategy_id,
            strategy_version=slot.identity.strategy_version,
            spec_sha256=slot.identity.spec_sha256,
            symbol=symbol,
            status=str(card["market_status"]),
            card_id=str(card["card_id"]),
            episode_id=card.get("episode_id"),
            episode_state=card.get("episode_state"),
            journal_path=str(journal.path),
            is_legacy_b2=False,
            reason=(card.get("reasons") or [None])[0],
            card=freeze_value(card),
        )

    def _run_eligible_drain_symbol(
        self,
        entry: CatalogEntry,
        slot: SelectionSlot,
        generation: SharedMarketGeneration,
        symbol: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> DrainOutcome:
        if entry.is_legacy_b2:
            adapter_obj = LegacyB2Adapter(entry.spec)
            journal = self._open_legacy_journal()
            active = adapter_obj.has_active_episode(journal, symbol)
            if active is None:
                return DrainOutcome(
                    strategy_id=slot.identity.strategy_id,
                    strategy_version=slot.identity.strategy_version,
                    spec_sha256=slot.identity.spec_sha256,
                    lane="ELIGIBLE",
                    symbol=symbol,
                    status="DRAINED_NO_ACTIVE_EPISODE",
                    card_id=None,
                    episode_id=None,
                    episode_state=None,
                    journal_path=str(journal.path),
                    occupied_symbol_for_cycle=False,
                )
            shared_adapter = SharedGenerationSnapshotAdapter(generation)
            snap = generation.symbols.get(symbol)
            scan = (
                snap.legacy_market.source.get("source_scan_id")
                if snap is not None and snap.legacy_market is not None
                else None
            )
            card, drain_status = adapter_obj.evaluate_legacy_drain(
                symbol,
                adapter=shared_adapter,
                journal=journal,
                scan=scan,
                as_of_ms=None if scan is not None else generation.cycle_ms,
                before_commit=before_commit,
            )
            assert card is not None
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="ELIGIBLE",
                symbol=symbol,
                status=drain_status,
                card_id=str(card["card_id"]),
                episode_id=card.get("episode_id"),
                episode_state=card.get("episode_state"),
                journal_path=str(journal.path),
                occupied_symbol_for_cycle=True,
                reason=(card.get("reasons") or [None])[0],
            )

        # V2 eligible strategy draining from its own originating journal.
        jpath = strategy_journal_path(self._shadow_root, slot.identity, lane="ELIGIBLE")
        if not jpath.exists():
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="ELIGIBLE",
                symbol=symbol,
                status="DRAINED_NO_ACTIVE_EPISODE",
                card_id=None,
                episode_id=None,
                episode_state=None,
                journal_path=str(jpath),
                occupied_symbol_for_cycle=False,
            )
        journal = self._open_v2_journal(entry, slot.identity, lane="ELIGIBLE", create=False)
        active = journal.has_active_episode(symbol, before_ms=generation.cycle_ms)
        if active is None:
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="ELIGIBLE",
                symbol=symbol,
                status="DRAINED_NO_ACTIVE_EPISODE",
                card_id=None,
                episode_id=None,
                episode_state=None,
                journal_path=str(journal.path),
                occupied_symbol_for_cycle=False,
            )
        eval_input, block_reason = slice_for_strategy(
            generation, entry.spec, symbol, prior_card=active, drain_only=True
        )
        if eval_input is None:
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="ELIGIBLE",
                symbol=symbol,
                status="DRAIN_HOLD_OFF_SCHEDULE"
                if block_reason == "SKIPPED_OFF_SCHEDULE"
                else "DRAIN_HOLD_DATA_BLOCKED",
                card_id=None,
                episode_id=active["episode_id"],
                episode_state=active["episode_state"],
                journal_path=str(journal.path),
                occupied_symbol_for_cycle=True,
                reason=block_reason,
            )
        strategy = entry.instantiate()
        output = strategy.evaluate_cycle(eval_input)
        # Hard guard: DRAIN_ONLY may NEVER open a new episode.
        require_contract(
            output.episode_id is None or output.episode_id == active["episode_id"],
            "DRAIN_NEW_EPISODE_FORBIDDEN",
        )
        card = journal.publish_evaluation(
            identity=slot.identity,
            eval_input=eval_input,
            output=output,
            before_commit=before_commit,
        )
        still_active = card.get("episode_state") in ACTIVE_EPISODE_STATES
        return DrainOutcome(
            strategy_id=slot.identity.strategy_id,
            strategy_version=slot.identity.strategy_version,
            spec_sha256=slot.identity.spec_sha256,
            lane="ELIGIBLE",
            symbol=symbol,
            status="DRAINING_ACTIVE" if still_active else "DRAINED_TERMINAL",
            card_id=str(card["card_id"]),
            episode_id=card.get("episode_id"),
            episode_state=card.get("episode_state"),
            journal_path=str(journal.path),
            occupied_symbol_for_cycle=True,
            reason=(card.get("reasons") or [None])[0],
        )

    def _run_shadow_drain_symbol(
        self,
        entry: CatalogEntry,
        slot: SelectionSlot,
        generation: SharedMarketGeneration,
        symbol: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> DrainOutcome:
        try:
            jpath = strategy_journal_path(self._shadow_root, slot.identity, lane="SHADOW")
            if not jpath.exists():
                return DrainOutcome(
                    strategy_id=slot.identity.strategy_id,
                    strategy_version=slot.identity.strategy_version,
                    spec_sha256=slot.identity.spec_sha256,
                    lane="SHADOW",
                    symbol=symbol,
                    status="DRAINED_NO_ACTIVE_EPISODE",
                    card_id=None,
                    episode_id=None,
                    episode_state=None,
                    journal_path=str(jpath),
                    occupied_symbol_for_cycle=False,
                )
            journal = self._open_v2_journal(entry, slot.identity, lane="SHADOW", create=False)
            active = journal.has_active_episode(symbol, before_ms=generation.cycle_ms)
            if active is None:
                return DrainOutcome(
                    strategy_id=slot.identity.strategy_id,
                    strategy_version=slot.identity.strategy_version,
                    spec_sha256=slot.identity.spec_sha256,
                    lane="SHADOW",
                    symbol=symbol,
                    status="DRAINED_NO_ACTIVE_EPISODE",
                    card_id=None,
                    episode_id=None,
                    episode_state=None,
                    journal_path=str(journal.path),
                    occupied_symbol_for_cycle=False,
                )
            eval_input, block_reason = slice_for_strategy(
                generation, entry.spec, symbol, prior_card=active, drain_only=True
            )
            if eval_input is None:
                return DrainOutcome(
                    strategy_id=slot.identity.strategy_id,
                    strategy_version=slot.identity.strategy_version,
                    spec_sha256=slot.identity.spec_sha256,
                    lane="SHADOW",
                    symbol=symbol,
                    status="DRAIN_HOLD_OFF_SCHEDULE"
                    if block_reason == "SKIPPED_OFF_SCHEDULE"
                    else "DRAIN_HOLD_DATA_BLOCKED",
                    card_id=None,
                    episode_id=active["episode_id"],
                    episode_state=active["episode_state"],
                    journal_path=str(journal.path),
                    occupied_symbol_for_cycle=False,
                    reason=block_reason,
                )
            strategy = entry.instantiate()
            output = strategy.evaluate_cycle(eval_input)
            require_contract(
                output.episode_id is None or output.episode_id == active["episode_id"],
                "DRAIN_NEW_EPISODE_FORBIDDEN",
            )
            card = journal.publish_evaluation(
                identity=slot.identity,
                eval_input=eval_input,
                output=output,
                before_commit=before_commit,
            )
            still_active = card.get("episode_state") in ACTIVE_EPISODE_STATES
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="SHADOW",
                symbol=symbol,
                status="DRAINING_ACTIVE" if still_active else "DRAINED_TERMINAL",
                card_id=str(card["card_id"]),
                episode_id=card.get("episode_id"),
                episode_state=card.get("episode_state"),
                journal_path=str(journal.path),
                occupied_symbol_for_cycle=False,
                reason=(card.get("reasons") or [None])[0],
            )
        except Exception as exc:  # noqa: BLE001 — intentional shadow drain fault isolation boundary
            return DrainOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                lane="SHADOW",
                symbol=symbol,
                status="SHADOW_EVAL_ERROR",
                card_id=None,
                episode_id=None,
                episode_state=None,
                journal_path=None,
                occupied_symbol_for_cycle=False,
                reason=f"{type(exc).__name__}:{_bounded_error_text(exc)}",
            )

    def _run_shadow_isolated(
        self,
        entry: CatalogEntry,
        slot: SelectionSlot,
        generation: SharedMarketGeneration,
        symbol: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> ShadowOutcome:
        """Execute one shadow strategy with airtight fault isolation from eligible/B2 lane."""
        journal: StrategyJournalV2 | None = None
        eval_input: StrategyEvaluationInput | None = None
        publish_started = False
        try:
            journal = self._open_v2_journal(entry, slot.identity, lane="SHADOW", create=True)
            prior = journal.active_card(symbol, before_ms=generation.cycle_ms)
            eval_input, block_reason = slice_for_strategy(
                generation, entry.spec, symbol, prior_card=prior, drain_only=False
            )
            if eval_input is None:
                blocked_status = "SKIPPED_OFF_SCHEDULE" if block_reason == "SKIPPED_OFF_SCHEDULE" else "DATA_BLOCKED"
                if entry.spec.strategy_id in SHADOW_STRATEGY_IDS:
                    blocked_status = NO_ELIGIBLE_STRATEGY
                return ShadowOutcome(
                    strategy_id=slot.identity.strategy_id,
                    strategy_version=slot.identity.strategy_version,
                    spec_sha256=slot.identity.spec_sha256,
                    symbol=symbol,
                    status=blocked_status,
                    card_id=None,
                    episode_id=prior.get("episode_id") if prior else None,
                    episode_state=prior.get("episode_state") if prior else None,
                    journal_path=str(journal.path),
                    reason=block_reason,
                )
            strategy = entry.instantiate()
            output = strategy.evaluate_cycle(eval_input)
            publish_started = True
            card = journal.publish_evaluation(
                identity=slot.identity,
                eval_input=eval_input,
                output=output,
                before_commit=before_commit,
            )
            return ShadowOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                symbol=symbol,
                status=str(card["market_status"]),
                card_id=str(card["card_id"]),
                episode_id=card.get("episode_id"),
                episode_state=card.get("episode_state"),
                journal_path=str(journal.path),
                reason=(card.get("reasons") or [None])[0],
                card_sha256=canonical_sha256(card) if (
                    entry.spec.strategy_id == SQUEEZE_OI_SHADOW_V1 and card["market_status"] == "WATCH"
                ) else None,
            )
        except Exception as exc:  # noqa: BLE001 — intentional shadow fault isolation boundary
            err_type = type(exc).__name__
            err_code = getattr(exc, "code", "SHADOW_EXCEPTION")
            detail = _bounded_error_text(exc)
            err_card_id: str | None = None
            if not publish_started and journal is not None and eval_input is not None:
                try:
                    diag = {
                        "error_type": err_type,
                        "error_code": str(err_code),
                        "detail": detail,
                    }
                    err_card = journal.publish_evaluation(
                        identity=slot.identity,
                        eval_input=eval_input,
                        output=StrategyEvaluationOutput(
                            market_status="SHADOW_EVAL_ERROR",
                            reasons=("SHADOW_EVAL_ERROR", str(err_code)),
                            diagnostics=diag,
                            events=(("SHADOW_EVAL_ERROR", diag),),
                        ),
                    )
                    err_card_id = str(err_card["card_id"])
                except Exception:  # noqa: BLE001 — shadow error persistence failure must never affect B2
                    err_card_id = None
            return ShadowOutcome(
                strategy_id=slot.identity.strategy_id,
                strategy_version=slot.identity.strategy_version,
                spec_sha256=slot.identity.spec_sha256,
                symbol=symbol,
                status="SHADOW_EVAL_ERROR",
                card_id=err_card_id,
                episode_id=None,
                episode_state=None,
                journal_path=str(journal.path) if journal is not None else None,
                reason=str(err_code),
                error_type=err_type,
            )
