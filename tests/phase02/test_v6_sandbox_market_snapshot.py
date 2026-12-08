"""Offline privacy and integrity checks for the minimum Sandbox snapshot."""

import sqlite3
from pathlib import Path

import pytest

from quant_agent_bridge.cli import product_facade
from quant_core.journal import Journal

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
