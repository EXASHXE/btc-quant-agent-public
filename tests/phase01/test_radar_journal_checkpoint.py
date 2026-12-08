"""Radar checkpoint: canonical parity, tamper rejection, and default-off."""
import json
import sqlite3

import pytest
from support import fresh_dir
from test_runtime import _fixture_scan

from quant_core.cli import evaluate
from quant_core.journal import Journal
from quant_core.model import DecisionError, digest, encode
from quant_core.radar_journal import (
    CHECKPOINT,
    CREDENTIAL,
    RadarJournalReader,
    radar_reader_from_env,
)
from quant_core.radar_runtime import active_symbols
from quant_core.reader import CoreJournalReader

KEY = b"\x18" * 32


@pytest.fixture
def journal_state(tmp_path):
    state = fresh_dir(tmp_path, "state")
    cp = fresh_dir(tmp_path, "checkpoint")
    first = _fixture_scan(state, 0)
    evaluate(state, first["scan"])
    path = state / "decision.sqlite"
    path.chmod(0o600)
    second = _fixture_scan(state, 1)
    evaluate(state, second["scan"])
    return state, cp


def new(journal_state, key=KEY):
    state, cp = journal_state
    return RadarJournalReader(state, cp, key=key)


def test_exact_snapshot_hit_and_query_parity(journal_state):
    state, cp = journal_state
    canonical = CoreJournalReader(state / "decision.sqlite").cards()
    cold = new(journal_state)
    cold.refresh()
    assert cold.verification_source == "FULL_CANONICAL"
    assert (cp / CHECKPOINT).stat().st_mode & 0o777 == 0o600
    warm = new(journal_state)
    warm.refresh()
    assert warm.verification_source == "EXACT_CHECKPOINT_HIT"
    assert warm.latest_cards() == sorted({c["symbol"]: c for c in canonical}.values(),
                                         key=lambda c: (c["evaluated_ms"], c["card_id"]))
    prior = warm.previous_cards()
    assert [c["card_id"] for c in prior] == [c["card_id"] for c in canonical]
    assert active_symbols(prior, canonical[-1]["evaluated_ms"]) == active_symbols(canonical, canonical[-1]["evaluated_ms"])
    assert all(warm.card(c["card_id"]) == c for c in canonical)
    assert warm.card("unknown") is None


def test_append_requires_new_canonical_audit(tmp_path):
    from quant_core.cli import _evaluate_unlocked, scan_lock

    state = fresh_dir(tmp_path, "state")
    cp = fresh_dir(tmp_path, "checkpoint")
    first_scan = _fixture_scan(state, 0)
    evaluate(state, first_scan["scan"])
    (state / "decision.sqlite").chmod(0o600)
    first = new((state, cp))
    first.refresh()
    second_scan = _fixture_scan(state, 1)
    with scan_lock(state):
        cards = _evaluate_unlocked(state, second_scan["scan"], radar_reader=first)
    assert cards
    assert first.verification_source == "FULL_CANONICAL"
    warm = new((state, cp))
    warm.refresh()
    assert warm.verification_source == "EXACT_CHECKPOINT_HIT"
    assert warm.latest_cards() == first.latest_cards()


@pytest.mark.parametrize("tamper", ["event", "card_rehash", "checkpoint_and_db"])
def test_modified_old_history_cannot_reuse_attestation(journal_state, tamper):
    state, cp = journal_state
    new(journal_state).refresh()
    path = state / "decision.sqlite"
    with sqlite3.connect(path) as db:
        table = "cards" if tamper == "card_rehash" else "events"
        name = "lock_" + table + "_UPDATE"
        trigger = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()[0]
        db.execute("DROP TRIGGER " + name)
        if table == "cards":
            ident, raw = db.execute("SELECT id,payload FROM cards ORDER BY as_of LIMIT 1").fetchone()
            value = json.loads(raw)
            value["reasons"].append("TAMPER")
            db.execute("UPDATE cards SET payload=?,payload_sha=? WHERE id=?", (encode(value), digest(value), ident))
        else:
            db.execute("UPDATE events SET payload='{}' WHERE seq=1")
        db.execute(trigger)
    if tamper == "checkpoint_and_db":
        from quant_core.radar_journal import _fingerprint
        stamp, sha = _fingerprint(path)
        record = json.loads((cp / CHECKPOINT).read_text())
        record.update(stamp=list(stamp), sha256=sha)
        (cp / CHECKPOINT).write_text(json.dumps(record))
    with pytest.raises(DecisionError, match="JOURNAL_"):
        new(journal_state).refresh()


@pytest.mark.parametrize("kind", ["bad_mac", "wrong_key", "wrong_version", "bad_mode", "symlink"])
def test_checkpoint_untrusted_falls_back_to_full(journal_state, kind):
    _, cp = journal_state
    new(journal_state).refresh()
    path = cp / CHECKPOINT
    key = KEY
    if kind == "wrong_key":
        key = b"\x19" * 32
    elif kind == "bad_mode":
        path.chmod(0o644)
    elif kind == "symlink":
        raw = path.read_bytes()
        path.unlink()
        target = cp / "other"
        target.write_bytes(raw)
        target.chmod(0o600)
        path.symlink_to(target)
    else:
        r = json.loads(path.read_text())
        r["mac" if kind == "bad_mac" else "verifier_sha256"] = "0" * 64
        path.write_text(json.dumps(r))
    reader = new(journal_state, key=key)
    reader.refresh()
    assert reader.verification_source == "FULL_CANONICAL"
    assert not path.is_symlink()
    assert path.stat().st_mode & 0o777 == 0o600


def test_default_off_and_scoped_credential(journal_state, monkeypatch, tmp_path):
    state, _ = journal_state
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert radar_reader_from_env(state) is None
    credentials = fresh_dir(tmp_path, "credentials")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    assert radar_reader_from_env(state) is None
    key_path = credentials / CREDENTIAL
    key_path.write_bytes(KEY)
    key_path.chmod(0o644)
    assert radar_reader_from_env(state) is None
    key_path.chmod(0o400)
    assert isinstance(radar_reader_from_env(state), RadarJournalReader)


def test_manual_event_invalidates_exact_checkpoint(journal_state):
    state, _ = journal_state
    r = new(journal_state)
    card = r.latest_cards()[0]
    Journal(state / "decision.sqlite").manual(
        card_id=card["card_id"], operator_id="fixture-manual", action="WATCH",
        time_ms=card["evaluated_ms"])
    changed = new(journal_state)
    changed.refresh()
    assert changed.verification_source == "FULL_CANONICAL"
    assert changed.card(card["card_id"]) == card
