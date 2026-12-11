"""Read and cache an exact local market publication for the V6 terminal."""

from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

from quant_core.admission import CausalAdapter
from quant_core.radar_runtime import radar_state_path
from quant_transport.routes import DAILY_USE_SYMBOLS

from . import advisory_v3
from ._primitives import BridgeError, card_evidence, positive_timestamp
from .market_summary_view import (
    SUMMARY_CADENCE_MS,
    ClosedPriceHistory,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
    project_closed_price_history,
)
from .public_history import read_projected_bars
from .publication_manifest import (
    PublicationManifestError,
    PublicationManifestStore,
    canonical_expected_symbols,
    resolve_manifest_path,
)


@dataclass(frozen=True, slots=True)
class CapturedMarket:
    view: object
    cards: dict
    contexts: dict
    history_by_symbol: dict[str, ClosedPriceHistory] = field(default_factory=dict)
    history_frames_by_symbol: dict[str, dict[str, ClosedPriceHistory]] = field(default_factory=dict)
    volume_by_symbol: dict = field(default_factory=dict)
    publication_manifest: dict | None = None


class MarketSnapshotCache:
    """One publication per isolated, read-only Sandbox facade; no private state."""
    def __init__(self, load, revision, *, clock=monotonic, ttl_seconds=300):
        self._load = load
        self._revision = revision
        self._clock = clock
        self._ttl = ttl_seconds
        self._lock = Lock()
        self._entry = None

    def __call__(self, *, force=False):
        with self._lock:
            key = self._revision()
            now = self._clock()
            if (not force and key is not None and self._entry is not None
                    and self._entry[0] == key and now - self._entry[1] < self._ttl):
                return self._entry[2]
            # A failed refresh must not fall back to the previous cached view.
            self._entry = None
            result = self._load()
            if key is not None and key == self._revision():
                self._entry = (key, self._clock(), result)
            return result


def capture_latest(interaction):
    """Reopen the most recent local publication without issuing a market request."""
    candidates = [card for card in interaction.facade.latest_cards()
                  if card.get("symbol") in DAILY_USE_SYMBOLS
                  and isinstance(card.get("evaluation_receipt"), dict)
                  and positive_timestamp(card["evaluation_receipt"].get("source_published_venue_ms"))]
    if not candidates:
        raise BridgeError("CLIENT05_NO_CAPTURE")
    source = max(candidates, key=lambda c: (c["evaluation_receipt"]["source_published_venue_ms"],
                                            c["evaluation_receipt"].get("source_scan_id", 0)))
    receipt = source["evaluation_receipt"]
    matching_cards = [
        card for card in candidates
        if all(card["evaluation_receipt"].get(key) == receipt.get(key)
               for key in ("source_publication_sha256", "source_scan_id", "bar_cutoff_venue_ms",
                           "source_published_venue_ms"))
    ]
    duplicate_symbols = len(matching_cards) != len({card.get("symbol") for card in matching_cards})
    rows = {card["symbol"]: card for card in matching_cards}
    if len(rows) < len(DAILY_USE_SYMBOLS) or duplicate_symbols:
        latest_ready = PublicationManifestStore(resolve_manifest_path(interaction.facade)).latest_ready()
        card_detail = getattr(interaction.facade, "card_detail", None)
        if (latest_ready is not None and callable(card_detail)
                and tuple(latest_ready.get("expected_symbols") or ()) == DAILY_USE_SYMBOLS):
            ready_cards = []
            for sym in DAILY_USE_SYMBOLS:
                cid = (latest_ready.get("card_ids") or {}).get(sym)
                if not cid:
                    ready_cards = []
                    break
                try:
                    detail = card_detail(cid)
                except (ValueError, KeyError, OSError):
                    ready_cards = []
                    break
                if (not isinstance(detail, dict) or detail.get("symbol") != sym
                        or not isinstance(detail.get("evaluation_receipt"), dict)
                        or detail["evaluation_receipt"].get("source_publication_sha256")
                        != latest_ready["source_publication_sha256"]
                        or detail["evaluation_receipt"].get("source_scan_id")
                        != latest_ready["source_scan_id"]
                        or detail["evaluation_receipt"].get("bar_cutoff_venue_ms")
                        != latest_ready["bar_cutoff_venue_ms"]
                        or detail["evaluation_receipt"].get("source_published_venue_ms")
                        != latest_ready["source_published_venue_ms"]):
                    ready_cards = []
                    break
                ready_cards.append(detail)
            if len(ready_cards) == len(DAILY_USE_SYMBOLS):
                source = ready_cards[0]
                receipt = source["evaluation_receipt"]
                matching_cards = ready_cards
                duplicate_symbols = False
                rows = {card["symbol"]: card for card in matching_cards}
    contexts = {}
    changes = {}
    histories = {}
    frame_histories = {}
    volume = {}
    for symbol, card in rows.items():
        try:
            contexts[symbol] = interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            continue
    cutoff = receipt.get("bar_cutoff_venue_ms")
    if not positive_timestamp(cutoff):
        raise BridgeError("CLIENT05_NO_CAPTURE")
    evidence = interaction.facade.state / "market_evidence.sqlite"
    if not evidence.is_file():
        evidence = radar_state_path(interaction.facade.state) / "market_evidence.sqlite"
    if evidence.is_file() and not getattr(interaction.facade, "projection_only", False):
        adapter = CausalAdapter(evidence)
        for symbol, card in rows.items():
            try:
                market = adapter.read(symbol, scan=receipt["source_scan_id"])
                if (market.source.get("source_publication_sha256") == receipt["source_publication_sha256"]
                        and market.cutoff_ms == cutoff):
                    bars = market.bars.get("4h", ())
                    published = card["evaluation_receipt"]["source_published_venue_ms"]
                    change = extract_causal_4h_change_from_bars(
                        bars, bar_cutoff_ms=cutoff, as_of_ms=published,
                        source_publication_sha256=receipt["source_publication_sha256"],
                    )
                    if change is not None:
                        changes[symbol] = change
                    if market.evaluated_ms == published:
                        history = project_closed_price_history(bars, cutoff_ms=cutoff, published_ms=published)
                        if history is not None:
                            histories[symbol] = history
                            volume[symbol] = advisory_v3.closed_bar_behavior(bars, history)
                        frames = {}
                        for frame in ("1h", "15m"):
                            extra = project_closed_price_history(
                                market.bars.get(frame, ()), cutoff_ms=cutoff,
                                published_ms=published, max_bars=32, frame=frame)
                            if extra is not None:
                                frames[frame] = extra
                        if frames:
                            frame_histories[symbol] = frames
            except (ValueError, OSError):
                continue
    projection_path = getattr(interaction.facade, "public_history_path", None)
    if projection_path is not None:
        for symbol, card in rows.items():
            published = card["evaluation_receipt"]["source_published_venue_ms"]
            frames = {}
            for frame in ("1h", "15m"):
                extra_bars = read_projected_bars(projection_path, card, frame=frame)
                extra = project_closed_price_history(
                    extra_bars, cutoff_ms=cutoff, published_ms=published, max_bars=32, frame=frame)
                if extra is not None:
                    frames[frame] = extra
            if frames:
                frame_histories[symbol] = frames
            bars = read_projected_bars(projection_path, card)
            if bars:
                published = card["evaluation_receipt"]["source_published_venue_ms"]
                histories[symbol] = project_closed_price_history(
                    bars, cutoff_ms=cutoff, published_ms=published, max_bars=32)
                volume[symbol] = advisory_v3.closed_bar_behavior(bars, histories[symbol])
                change = extract_causal_4h_change_from_bars(
                    bars, bar_cutoff_ms=cutoff, as_of_ms=published,
                    source_publication_sha256=receipt["source_publication_sha256"])
                if change is not None:
                    changes[symbol] = change
    tick = cutoff - cutoff % SUMMARY_CADENCE_MS
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick, now_ms=max(c["evaluated_ms"] for c in rows.values()),
        cards=list(rows.values()), contexts_by_symbol=contexts, causal_4h_change_by_symbol=changes,
        latest_in_window=True,
    )
    view_rows = {row.symbol: row for row in view.rows}
    publication_matches_view = (
        view.evidence_lane == "GENUINE"
        and view.source_publication_sha256 == receipt.get("source_publication_sha256")
        and view.source_scan_id == receipt.get("source_scan_id")
        and view.as_of_ms == receipt.get("source_published_venue_ms")
    )
    completed_symbols = []
    if publication_matches_view and not duplicate_symbols:
        for symbol in DAILY_USE_SYMBOLS:
            card = rows.get(symbol)
            row = view_rows.get(symbol)
            if card is not None and row is not None and row.valid_fact and card_evidence(card) == "GENUINE":
                completed_symbols.append(symbol)
    try:
        # The consumer never publishes READY; only a completed Radar scan may do so.
        observed = PublicationManifestStore._manifest(
            source_publication_sha256=receipt.get("source_publication_sha256"),
            source_scan_id=receipt.get("source_scan_id"),
            bar_cutoff_venue_ms=cutoff,
            source_published_venue_ms=receipt.get("source_published_venue_ms"),
            expected_symbols=canonical_expected_symbols(view.configured_symbols),
            completed_symbols=completed_symbols,
            card_ids={symbol: rows[symbol]["card_id"] for symbol in completed_symbols},
        )
        manifest = None
        if observed["status"] == "READY":
            manifest = PublicationManifestStore(resolve_manifest_path(interaction.facade)).read_ready(
                observed["generation_id"],
            )
        if manifest != observed:
            manifest = observed | {
                "status": "INCOMPLETE", "manifest_sha256": None,
                "reason": "PRODUCER_MANIFEST_NOT_READY",
            }
    except PublicationManifestError:
        raise BridgeError("PUBLICATION_INCOMPLETE") from None
    return CapturedMarket(view, rows, contexts, histories, frame_histories, volume, manifest)
