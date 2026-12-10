"""Opt-in assembly of immutable V2 contexts from already collected publications."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from .admission import read_store
from quant_transport.routes import SYMBOLS

from .collector import ORIGIN_GENUINE
from .radar_snapshot import SnapshotError, admit_publication_bars, build_snapshot, publish_snapshot
from .rolling_cache import DB_FILENAME, NAMESPACE_DIRS, ROOT_SUBDIR, CacheError, RollingCache

# This is a bounded bootstrap from the existing evidence store. Missing
# windows are reported by build_snapshot and never filled with inferred rows.
BOOTSTRAP_PUBLICATIONS = 8
FIVE_MINUTE_MS = 300_000
BOOTSTRAP_SPACING_MS = 32 * FIVE_MINUTE_MS


def radar_state_path(operator_state: Path) -> Path:
    """Resolve the production journal separately from explicit offline state."""
    paths = _configured_paths()
    if paths is not None and operator_state == paths.operator:
        return paths.radar
    return operator_state.with_name(operator_state.name + "-radar-v2")


def _configured_paths():
    if os.environ.get("QUANT_RUNTIME_CONFIG"):
        from quant_runtime import RuntimePaths
        return RuntimePaths.configured()
    return None


def radar_feishu_config(state: Path) -> Path:
    paths = _configured_paths()
    if paths is not None and paths.profile != "legacy" and state == paths.operator:
        return paths.config / "credentials" / "radar-feishu.json"
    return state / "feishu.json"


def _cache_root(state: Path, namespace: str) -> Path:
    paths = _configured_paths()
    if paths is not None and paths.profile != "legacy" and state == paths.operator and namespace == "LIVE_PUBLIC":
        return paths.cache
    return radar_state_path(state)


def collection_cache(state: Path, origin: str):
    """Read an existing rolling cache without initializing a cold or damaged lane."""
    namespace = "LIVE_PUBLIC" if origin == ORIGIN_GENUINE else "RESEARCH_OFFLINE"
    try:
        return RollingCache(_cache_root(state, namespace), namespace)
    except (CacheError, OSError, sqlite3.Error, ValueError):
        return None


def _prior_publications(evidence: Path, scan: int, visible: int, origin: str) -> list[tuple[int, int]]:
    result = []
    limit = visible - 1
    with read_store(evidence) as db:
        for _ in range(BOOTSTRAP_PUBLICATIONS):
            row = db.execute(
                "SELECT p.scan,p.visible_ms FROM publications p JOIN runs r ON r.id=p.scan "
                "WHERE r.state='COMPLETE' AND r.stage='S3_PLAN_A' AND r.origin=? "
                "AND p.scan<? AND p.visible_ms<=? ORDER BY p.visible_ms DESC,p.scan DESC LIMIT 1",
                (origin, scan, limit),
            ).fetchone()
            if row is None:
                break
            result.append((row["scan"], row["visible_ms"]))
            limit = row["visible_ms"] - BOOTSTRAP_SPACING_MS
    return list(reversed(result))


def assemble_contexts(state: Path, payload: dict, cards: list[dict], *, origin: str) -> list[dict]:
    """Build each card once. Keep the B2 card and the scan receipt independently usable."""
    from .cli import private_state

    namespace = "LIVE_PUBLIC" if origin == ORIGIN_GENUINE else "RESEARCH_OFFLINE"
    evidence = state / "market_evidence.sqlite"
    root = radar_state_path(state)
    scan, visible = payload["scan"], payload["as_of_ms"]
    try:
        cache_root = _cache_root(state, namespace)
        cold = not (cache_root / ROOT_SUBDIR / NAMESPACE_DIRS[namespace] / DB_FILENAME).exists()
        cache = RollingCache(private_state(cache_root), namespace, create=True)
        history = _prior_publications(evidence, scan, visible, origin) if cold else []
    except (CacheError, SnapshotError, OSError, sqlite3.Error, ValueError) as exc:
        return [
            {"card_id": card["card_id"], "cache": "BLOCKED", "context": "NOT_PUBLISHED",
             "reason": getattr(exc, "code", type(exc).__name__)}
            for card in cards
        ]

    results = []
    for card in cards:
        result = {"card_id": card["card_id"], "cache": "BLOCKED", "context": "NOT_PUBLISHED"}
        try:
            symbol = card["symbol"]
            current = admit_publication_bars(
                evidence, symbol, namespace=namespace, scan=scan, as_of_ms=visible, expected_origin=origin,
                for_collection_cache=True,
            )
            receipt = card.get("evaluation_receipt") or {}
            if (
                current.scan_id != receipt.get("source_scan_id")
                or current.symbol != symbol
                or current.namespace != namespace
                or current.publication_sha != receipt.get("source_publication_sha256")
                or current.visible_ms != visible
                or current.visible_ms != receipt.get("source_published_venue_ms")
                or current.bar_cutoff_ms != receipt.get("bar_cutoff_venue_ms")
                or origin != receipt.get("source_origin")
                or card.get("evidence") != receipt.get("source_lane")
            ):
                raise SnapshotError("PUBLICATION_BINDING")
            history_rejected = 0
            for past_scan, past_visible in history:
                try:
                    prior = admit_publication_bars(
                        evidence, symbol, namespace=namespace, scan=past_scan, as_of_ms=past_visible,
                        expected_origin=origin,
                        for_collection_cache=True,
                    )
                    cache.ingest(prior.bars)
                except (SnapshotError, CacheError, sqlite3.Error, ValueError):
                    history_rejected += 1
            generation = cache.ingest(current.bars)
            result.update(cache="INGESTED", generation=generation, history_rejected=history_rejected)
            envelope = build_snapshot(
                cache, card=card, bar_cutoff_ms=current.bar_cutoff_ms, tick=current.tick,
                funding=current.funding,
                evidence={"publication_sha": current.publication_sha, "basis": current.basis,
                          "observation_shas": current.funding_shas},
            )
            context = envelope["context"]
            if context["generation"] != generation:
                raise SnapshotError("CACHE_GENERATION_CHANGED")
            publish_snapshot(root, envelope)
            result.update(context=context["context_status"], reason=context["context_reason"],
                          context_sha=envelope["context_sha"], publication_sha=current.publication_sha)
        except (CacheError, SnapshotError, OSError, sqlite3.Error, ValueError) as exc:
            result["reason"] = getattr(exc, "code", type(exc).__name__)
        results.append(result)
    return results


def active_symbols(cards: list[dict], now_ms: int, *, symbols=SYMBOLS) -> tuple[str, ...]:
    """Only fresh, current, genuine episodes can authorize an intermediate tick."""
    from .collector import GENUINE

    latest = {card["symbol"]: card for card in cards}  # Canonical reader sorts ascending.
    eligible = []
    for symbol in symbols:
        card = latest.get(symbol) or {}
        episode = card.get("episode") or {}
        receipt = card.get("evaluation_receipt") or {}
        observed = receipt.get("source_published_venue_ms")
        expires = episode.get("expires_at_ms")
        deadline = episode.get("trigger_deadline_ms")
        if (
            card.get("evidence") == receipt.get("source_lane") == GENUINE
            and receipt.get("source_origin") == ORIGIN_GENUINE
            and card.get("market_status") in {"WATCH", "EXECUTABLE"}
            and card.get("episode_state") in {"CANDIDATE", "TRIGGERED", "EXECUTABLE"}
            and card.get("episode_id") == episode.get("episode_id") and card.get("episode_id")
            and type(observed) is int and 0 <= now_ms - observed <= 1_200_000
            and type(expires) is int and now_ms < expires
            and (card.get("trigger") is not None or type(deadline) is int and now_ms <= deadline)
        ):
            eligible.append(symbol)
    return tuple(eligible)
