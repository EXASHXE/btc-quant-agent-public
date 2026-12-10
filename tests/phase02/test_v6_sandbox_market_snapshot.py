"""Offline privacy and integrity checks for the minimum Sandbox snapshot."""

import sqlite3
from pathlib import Path

import pytest

from quant_agent_bridge.cli import product_facade
from quant_core.engine_v1 import base_card
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY

RELAY = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"


def test_public_snapshot_excludes_manual_events_and_private_files(
    private_state,
    write_card,
    tmp_path,
    monkeypatch,
):
    monkeypatch.syspath_prepend(str(RELAY))
    from stage_sandbox_market_snapshot import stage

    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    Journal(private_state / "decision.sqlite").manual(
        card_id=card["card_id"],
        operator_id="fixture-owner",
        action="NOTE",
        time_ms=card["evaluated_ms"] + 1,
        note="fixture private note",
    )
    (private_state / "private-fixture.json").write_text("fixture-only")
    target = tmp_path / "public-snapshot"
    stage(private_state, target)
    assert product_facade(target).latest_cards() == [card]
    assert not (target / "private-fixture.json").exists()
    with sqlite3.connect((target / "decision.sqlite").as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("SELECT kind FROM events").fetchall() == [("PUBLICATION",)]
    assert len(Journal(private_state / "decision.sqlite").events()) == 2
    with pytest.raises(ValueError, match="SNAPSHOT_PATH_INVALID"):
        stage(private_state, target)


def test_snapshot_rejects_synthetic_source(private_state, write_card, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RELAY))
    from stage_sandbox_market_snapshot import stage

    write_card(status="NO_SETUP")
    target = tmp_path / "public-snapshot"
    with pytest.raises(ValueError, match="SNAPSHOT_CARD_NOT_GENUINE"):
        stage(private_state, target)
    assert not target.exists()


def test_advisory_snapshot_requires_matching_ready_producer_manifest(
    private_state, tmp_path, monkeypatch,
):
    from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME, PublicationManifestStore

    monkeypatch.syspath_prepend(str(RELAY))
    import stage_sandbox_market_snapshot as snapshot

    monkeypatch.setattr(snapshot, "DAILY_USE_SYMBOLS", ("BTCUSDT",))
    stamp = 1_735_689_720_000
    lane = "PERSONAL_PUBLIC_MARKET_GENUINE"
    card = base_card("BTCUSDT", stamp, {
        "source_lane": lane, "source_origin": "PERSONAL_TRANSPORT_V3",
        "source_publication_sha256": "a" * 64, "source_scan_id": 1, "source_lineage": "b" * 64,
        "source_published_venue_ms": stamp, "bar_cutoff_venue_ms": stamp - 1,
    }, card_id="c" * 64, evidence=lane, market_status="NO_SETUP", policy=DEFAULT_POLICY.data())
    journal = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    with journal.connect(write=True) as db:
        card = journal.publish(db, card, [("PUBLICATION", {"evaluated_venue_ms": stamp, "status": "NO_SETUP"})])
    manifest_path = private_state / MANIFEST_DB_NAME
    target = tmp_path / "public-snapshot"
    with pytest.raises(ValueError, match="SNAPSHOT_PRODUCER_MANIFEST_NOT_READY"):
        snapshot.stage(private_state, target, manifest_source=manifest_path)
    assert not target.exists() and not manifest_path.exists()

    producer = PublicationManifestStore(manifest_path).publish_cards([card], expected_symbols=("BTCUSDT",))
    snapshot.stage(private_state, target, manifest_source=manifest_path)
    sealed = target / MANIFEST_DB_NAME
    assert PublicationManifestStore(sealed).read_ready(producer["generation_id"]) == producer
    assert sealed.stat().st_mode & 0o777 == 0o400


def test_sealed_snapshot_revision_tracks_file_changes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(RELAY))
    from run_feishu_long_connection import ReadOnlyMarketFacade

    root = tmp_path / "market"
    ctx = root / "radar-v2" / "card-context"
    ctx.mkdir(parents=True)
    decision = root / "decision.sqlite"
    history = root / "public_history_4h.json"
    card = ctx / "card.json"
    for p in (decision, history, card):
        p.write_bytes(b"sealed")
        p.chmod(0o400)
    facade = ReadOnlyMarketFacade(SimpleNamespace(state=root, s9_gate=None), tmp_path / "sandbox")
    key = facade.public_snapshot_revision()
    assert key is not None and facade.public_snapshot_revision() == key
    newer = root / "new.json"
    newer.write_bytes(b"replacement")
    newer.chmod(0o400)
    newer.replace(history)
    assert facade.public_snapshot_revision() not in (key, None)
    card.chmod(0o600)
    assert facade.public_snapshot_revision() is None
    card.chmod(0o400)
    (root / "decision.sqlite-wal").touch()
    assert facade.public_snapshot_revision() is None
