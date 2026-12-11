"""Tests for R5 23 -> 9 runtime SQLite data domain consolidation & migration script."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from quant_agent_bridge.advisory_types import EventAdvisoryPolicy
from quant_agent_bridge.ai_workspace import ReviewBinding, ReviewLedger
from quant_agent_bridge.feishu_interaction import FeishuInteraction
from quant_agent_bridge.guardian_incidents import GuardianIncidentLedger
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.opportunity_watchlist import OpportunityWatchlist
from quant_agent_bridge.outbox import (
    CARD_UPDATES_APP_ID,
    CARD_UPDATES_NAME,
    OUTBOX_NAME,
    SUMMARY_DELIVERY_APP_ID,
    SUMMARY_DELIVERY_NAME,
    CardUpdateKey,
    CardUpdateOutbox,
    DeliveryKey,
    Outbox,
    SummaryDeliveryKey,
    SummaryDeliveryOutbox,
)
from quant_agent_bridge.publication_manifest import (
    MANIFEST_DB_NAME,
    PublicationManifestStore,
    resolve_manifest_path,
)
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.model import digest
from quant_core.monitoring_contracts import (
    CANDIDATE_SCHEMA,
    CandidateEventV1,
    MarketSnapshotV1,
    RadarSnapshotV1,
    utc_timestamp,
)
from quant_core.prospective_scorecard import ProspectiveScorecard
from quant_core.runtime_telemetry import CycleTelemetry, RuntimeTelemetry, RuntimeTelemetryViewV1
from quant_transport.routes import DAILY_USE_SYMBOLS
from quant_transport.sqlite_util import (
    DELIVERY_DOMAIN_APP_ID,
    RADAR_OPS_DOMAIN_APP_ID,
    RADAR_OPS_DOMAIN_DB,
    WORKSPACE_DOMAIN_APP_ID,
    WORKSPACE_DOMAIN_DB,
)

REPO = Path(__file__).resolve().parents[2]
TICK = 1_735_689_600_000


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _load_module(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_delivery_domain_four_in_one_and_append_only_triggers(tmp_path):
    state = tmp_path / "operator"
    state.mkdir(mode=0o700)

    outbox = Outbox(state)
    dkey = DeliveryKey(_sha("c1"), HOME_CHAT, _sha("p1"))
    assert outbox.claim(dkey) is None
    assert outbox.finish(dkey, "PROVIDER_ACK", "om_msg_1")["status"] == "SENT"

    cu = CardUpdateOutbox(state)
    ckey = CardUpdateKey("om_msg_1", HOME_CHAT, _sha("ep1"), _sha("c1"), _sha("pub1"), 1, "WATCH", _sha("p1"))
    assert cu.record_initial_delivery(ckey)["status"] == "UPDATED"
    assert cu.path == state / OUTBOX_NAME

    sd = SummaryDeliveryOutbox(state)
    skey = SummaryDeliveryKey(HOME_CHAT, TICK, _sha("cfg"), _sha("pub1"), _sha("sum1"), _sha("uni"), _sha("pay"))
    assert sd.claim(skey) is None
    assert sd.finish(skey, "PROVIDER_ACK", "om_sum_1")["status"] == "SENT"
    assert sd.path == state / OUTBOX_NAME

    manifest_store = PublicationManifestStore(resolve_manifest_path(state))
    assert manifest_store.path == state / OUTBOX_NAME
    manifest = manifest_store.publish(
        source_publication_sha256=_sha("pub1"),
        source_scan_id=1,
        bar_cutoff_venue_ms=TICK,
        source_published_venue_ms=TICK + 15_000,
        expected_symbols=DAILY_USE_SYMBOLS,
        completed_symbols=DAILY_USE_SYMBOLS,
        card_ids={sym: _sha(sym) for sym in DAILY_USE_SYMBOLS},
    )
    assert manifest["status"] == "READY"
    assert manifest_store.latest_ready()["generation_id"] == manifest["generation_id"]

    # Only bridge_outbox.sqlite was created (4 -> 1).
    assert sorted(p.name for p in state.glob("*.sqlite")) == [OUTBOX_NAME]
    with sqlite3.connect(state / OUTBOX_NAME) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == DELIVERY_DOMAIN_APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        triggers = {
            r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger'").fetchall()
        }
        assert len(triggers) == 10
        with pytest.raises(sqlite3.IntegrityError, match="OUTBOX_APPEND_ONLY"):
            db.execute("DELETE FROM delivery_events")
        with pytest.raises(sqlite3.IntegrityError, match="OUTBOX_APPEND_ONLY"):
            db.execute("DELETE FROM card_update_events")
        with pytest.raises(sqlite3.IntegrityError, match="OUTBOX_APPEND_ONLY"):
            db.execute("DELETE FROM summary_delivery_events")

    # Preflight read-only check passes cleanly on the consolidated bridge_outbox.sqlite.
    preflight = _load_module("infrastructure/s6-radar/preflight_radar.py", "preflight_test_mod")
    with preflight._readonly_sqlite(state / OUTBOX_NAME, preflight.OUTBOX_APP_ID, "bridge_outbox.sqlite") as odb:
        assert odb.execute("SELECT COUNT(*) FROM delivery_events").fetchone()[0] == 2


def test_delivery_domain_transitional_readonly_fallback(tmp_path):
    """Read-only lookups can still read pre-consolidation legacy files before cutover."""
    state = tmp_path / "legacy_op"
    state.mkdir(mode=0o700)

    # Seed legacy standalone bridge_card_updates.sqlite & bridge_summary_deliveries.sqlite & manifest DB.
    cu_db = state / CARD_UPDATES_NAME
    with sqlite3.connect(cu_db) as db:
        db.execute(
            "CREATE TABLE card_message_anchors (original_message_id TEXT PRIMARY KEY, "
            "receive_id TEXT NOT NULL, episode_id TEXT NOT NULL, created_ms INTEGER NOT NULL) WITHOUT ROWID"
        )
        db.execute("INSERT INTO card_message_anchors VALUES ('om_leg_1', ?, 'ep1', ?)", (HOME_CHAT, TICK))
        db.execute(f"PRAGMA application_id={CARD_UPDATES_APP_ID}")
        db.execute("PRAGMA user_version=1")
    cu_db.chmod(0o600)

    sd_db = state / SUMMARY_DELIVERY_NAME
    with sqlite3.connect(sd_db) as db:
        db.execute(
            "CREATE TABLE summary_slots (receive_id TEXT NOT NULL, tick_ms INTEGER NOT NULL, "
            "config_sha256 TEXT NOT NULL, source_publication_sha256 TEXT NOT NULL, summary_id TEXT NOT NULL, "
            "universe_digest TEXT NOT NULL, payload_digest TEXT NOT NULL, created_ms INTEGER NOT NULL, "
            "PRIMARY KEY(receive_id, tick_ms, config_sha256)) WITHOUT ROWID"
        )
        db.execute(
            "CREATE TABLE summary_delivery_events (seq INTEGER PRIMARY KEY, receive_id TEXT NOT NULL, "
            "tick_ms INTEGER NOT NULL, config_sha256 TEXT NOT NULL, source_publication_sha256 TEXT NOT NULL, "
            "summary_id TEXT NOT NULL, payload_digest TEXT NOT NULL, state TEXT NOT NULL, "
            "time_ms INTEGER NOT NULL, message_id TEXT)"
        )
        db.execute(
            "INSERT INTO summary_slots VALUES (?,?,?,?,?,?,?,?)",
            (HOME_CHAT, TICK, _sha("c"), _sha("p"), _sha("s"), _sha("u"), _sha("pay"), TICK),
        )
        db.execute(
            "INSERT INTO summary_delivery_events VALUES (1,?,?,?,?,?,?, 'PROVIDER_ACK', ?, 'om_sum_leg')",
            (HOME_CHAT, TICK, _sha("c"), _sha("p"), _sha("s"), _sha("pay"), TICK),
        )
        db.execute(f"PRAGMA application_id={SUMMARY_DELIVERY_APP_ID}")
        db.execute("PRAGMA user_version=1")
    sd_db.chmod(0o600)

    legacy_manifest = PublicationManifestStore(state / MANIFEST_DB_NAME)
    published = legacy_manifest.publish(
        source_publication_sha256=_sha("pub_leg"),
        source_scan_id=5,
        bar_cutoff_venue_ms=TICK,
        source_published_venue_ms=TICK + 15_000,
        expected_symbols=DAILY_USE_SYMBOLS,
        completed_symbols=DAILY_USE_SYMBOLS,
        card_ids={sym: _sha(sym) for sym in DAILY_USE_SYMBOLS},
    )

    assert CardUpdateOutbox.read_anchor_created_ms(state, "om_leg_1") == TICK
    assert SummaryDeliveryOutbox(state, read_only=True).has_acknowledged_message(
        receive_id=HOME_CHAT, message_id="om_sum_leg"
    )
    assert PublicationManifestStore(resolve_manifest_path(state)).latest_ready()["generation_id"] == published["generation_id"]
    assert not (state / OUTBOX_NAME).exists()


def test_radar_ops_domain_three_in_one_and_guardian_isolation(tmp_path):
    radar = tmp_path / "radar"
    radar.mkdir(mode=0o700)
    ops_db = radar / RADAR_OPS_DOMAIN_DB

    cadence = _load_module("infrastructure/s6-radar/cadence_policy.py", "cadence_test_mod")
    ledger = cadence.TickLedger(ops_db)
    assert ledger.reserve(TICK, {"requests": 10, "weight": 20}, (100, 1000, 2000)) == "RESERVED"

    bus = EventBus(ops_db, EventBusPolicy(enabled=True))
    ep_id = _sha("ep1")
    card_id = _sha("card1")
    pub_sha = _sha("pub1")
    tick_utc = utc_timestamp(TICK)
    cooldown_key = digest([CANDIDATE_SCHEMA, "BTCUSDT", "B2", "WATCH", (ep_id,)])
    event_id = digest([cooldown_key, tick_utc, card_id, pub_sha])
    ev = CandidateEventV1(
        schema=CANDIDATE_SCHEMA,
        event_id=event_id,
        symbol="BTCUSDT",
        tick_utc=tick_utc,
        event_type="WATCH",
        source_card_id=card_id,
        source_publication_sha256=pub_sha,
        source_lane="PERSONAL_PUBLIC_MARKET_GENUINE",
        evaluated_utc=utc_timestamp(TICK + 5_000),
        strategy="B2",
        episode_id=ep_id,
        market_status="WATCH",
        cooldown_key=cooldown_key,
        previous_signal=None,
        market=MarketSnapshotV1(utc_timestamp(TICK + 1_000), utc_timestamp(TICK), "100", "101", "100.5"),
        radar=RadarSnapshotV1(_sha("ctx"), _sha("src"), "OK", "1D_UP|4H_UP", None, None),
    )
    assert bus.publish((ev,), now_ms=TICK + 10_000) == {ev.event_id: "ENQUEUED"}

    tel = RuntimeTelemetry(ops_db)
    tel.record(CycleTelemetry(utc_timestamp(TICK), 120, 10, 20, "FULL_FALLBACK", "CLOSED", 1, 0, 0, "{}", 2048))
    recent = RuntimeTelemetryViewV1.read_recent(ops_db, limit=5)
    assert len(recent) == 1 and recent[0].cycle.duration_ms == 120

    # Guardian & Scorecard remain cleanly isolated with their own APP_IDs.
    guardian_ledger = cadence.TickLedger(radar / "guardian_ticks.sqlite")
    assert guardian_ledger.reserve(TICK, {"requests": 2, "weight": 0}, (1440, 14400, 0)) == "RESERVED"
    sc = ProspectiveScorecard(radar / "prospective_scorecard.sqlite")
    assert sc.capture(()) == 0

    with sqlite3.connect(ops_db) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == RADAR_OPS_DOMAIN_APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    with sqlite3.connect(radar / "guardian_ticks.sqlite") as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == cadence.APP_ID


def test_workspace_domain_five_in_one_and_shared_watch_entry_atomicity(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir(mode=0o700)
    ws_db = ws / WORKSPACE_DOMAIN_DB

    # 1. Watchlist + FeishuInteraction._watch_entry in ONE shared transaction (zero deadlock!)
    watchlist = OpportunityWatchlist(ws_db)
    card = {
        "card_id": _sha("card_w1"),
        "episode_id": _sha("ep_w1"),
        "symbol": "BTCUSDT",
        "market_status": "WATCH",
    }
    interaction = FeishuInteraction(
        policy=ws / "unused_policy.json",
        facade=SimpleNamespace(state=ws),
        watchlist=watchlist,
        journal=SimpleNamespace(),
        memory=SimpleNamespace(),
        market_context=lambda **_kw: {},
    )
    actor = "human:" + _sha("owner")
    req_id = _sha("req_1")
    entry = interaction._watch_entry(
        {"action": "track", "episode_id": card["episode_id"], "note": "follow setup"},
        card,
        actor,
        req_id,
        TICK + 10_000,
        None,
    )
    assert entry.state == "WATCH"
    assert watchlist.effective_attention(card["episode_id"])[0] == "FOLLOWED"
    assert not (ws / "feishu_ingress.sqlite").exists()

    # 2. ReviewLedger + GuardianIncidentLedger share workspace_state.sqlite seamlessly.
    review_ledger = ReviewLedger(ws_db, lambda: TICK + 20_000, EventAdvisoryPolicy(enabled=True))
    review_ledger.ensure()
    binding = ReviewBinding(
        origin=FeishuOrigin("ou_owner", HOME_CHAT, "om_card_1", TICK + 15_000),
        action={"surface": "overview", "snapshot": _sha("snap1"), "action": "market_ai", "revision": 1},
        event_id=_sha("ev_rev1"),
        expires_ms=TICK + 600_000,
    )
    state_code, _ = review_ledger.request(binding, _sha("leg_1"), input_digest=_sha("in_1"), may_enqueue=True)
    assert state_code == "QUEUED"

    inc_ledger = GuardianIncidentLedger(ws_db)
    assert inc_ledger.list_incidents() == ()

    # 3. Verify atomic rollback when watch_actions fails inside _watch_entry (no partial watchlist commit!).
    fail_req_id = _sha("req_fail")
    with sqlite3.connect(ws_db) as db:
        db.execute(
            "CREATE TRIGGER fail_second_watch_action BEFORE INSERT ON watch_actions "
            f"WHEN NEW.request_id = '{fail_req_id}' BEGIN SELECT RAISE(ABORT, 'SIMULATED_INGRESS_FAIL'); END",
        )
    with pytest.raises(sqlite3.IntegrityError, match="SIMULATED_INGRESS_FAIL"):
        interaction._watch_entry(
            {"action": "skip", "episode_id": card["episode_id"], "note": "should rollback"},
            card,
            actor,
            fail_req_id,
            TICK + 30_000,
            None,
        )
    # Watchlist must still be WATCH (not partially updated to SKIP)!
    assert watchlist.effective_attention(card["episode_id"])[0] == "FOLLOWED"

    # Only workspace_state.sqlite exists in workspace/!
    assert sorted(p.name for p in ws.glob("*.sqlite")) == [WORKSPACE_DOMAIN_DB]
    with sqlite3.connect(ws_db) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == WORKSPACE_DOMAIN_APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1


def test_consolidation_script_apply_verify_rollback_and_delta_guard(tmp_path):
    tool = _load_module("infrastructure/runtime-foundation/consolidate_runtime_data.py", "consolidate_mod")
    root = tmp_path / "live"
    for sub in ("operator", "radar", "workspace"):
        (root / sub).mkdir(parents=True, mode=0o700)

    # Seed legacy files across all 3 domains + retired files + untouched DBs.
    with sqlite3.connect(root / "operator/bridge_outbox.sqlite") as db:
        db.execute("CREATE TABLE delivery_events (seq INTEGER PRIMARY KEY, card_id TEXT NOT NULL)")
        db.execute("INSERT INTO delivery_events VALUES (1, 'c1')")
        db.execute("CREATE TRIGGER no_delete BEFORE DELETE ON delivery_events BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END")
        db.execute(f"PRAGMA application_id={tool.DELIVERY_APP_ID}")
        db.execute("PRAGMA user_version=1")
    with sqlite3.connect(root / "operator/bridge_card_updates.sqlite") as db:
        db.execute("CREATE TABLE card_message_anchors (original_message_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL) WITHOUT ROWID")
        db.execute("INSERT INTO card_message_anchors VALUES ('om_1', 'ep1')")
        db.execute(f"PRAGMA application_id={CARD_UPDATES_APP_ID}")
        db.execute("PRAGMA user_version=1")
    with sqlite3.connect(root / "radar/recurrence.sqlite") as db:
        db.execute("CREATE TABLE ticks (tick INTEGER PRIMARY KEY, state TEXT NOT NULL)")
        db.execute("INSERT INTO ticks VALUES (1000, 'RESERVED')")
        db.execute("PRAGMA application_id=0x51533554")
    with sqlite3.connect(root / "radar/runtime_telemetry.sqlite") as db:
        db.execute("CREATE TABLE runtime_cycles (id INTEGER PRIMARY KEY, duration_ms INTEGER NOT NULL)")
        db.execute("INSERT INTO runtime_cycles VALUES (1, 42)")
        db.execute("PRAGMA application_id=0x51573254")
    with sqlite3.connect(root / "workspace/opportunity_watchlist.sqlite") as db:
        db.execute("CREATE TABLE watchlist (episode_id TEXT PRIMARY KEY, state TEXT NOT NULL) WITHOUT ROWID")
        db.execute("INSERT INTO watchlist VALUES ('ep1', 'WATCH')")
        db.execute("PRAGMA application_id=0x51574154")
    with sqlite3.connect(root / "workspace/feishu_ingress.sqlite") as db:
        db.execute("CREATE TABLE watch_actions (request_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL) WITHOUT ROWID")
        db.execute("INSERT INTO watch_actions VALUES ('r1', 'ep1')")
        db.execute("PRAGMA application_id=0x5146494E")
    with sqlite3.connect(root / "radar/opportunity_watchlist.sqlite") as db:
        db.execute("CREATE TABLE watchlist (episode_id TEXT PRIMARY KEY, state TEXT NOT NULL) WITHOUT ROWID")
        db.execute("CREATE TABLE opportunity_details (source_card_id TEXT PRIMARY KEY, payload TEXT) WITHOUT ROWID")
        db.execute("INSERT INTO opportunity_details VALUES ('c_old', '{}')")
    for p in root.rglob("*.sqlite"):
        p.chmod(0o600)

    # 1. Rehearsal leaves live root completely untouched.
    staging = tmp_path / "staging"
    rehearsal = tool.run_rehearsal(live_root=root, staging_dir=staging)
    assert rehearsal["overall_status"] == "PASS"
    assert rehearsal["rollback_roundtrip"]["byte_for_byte_hash_verified"] is True
    assert not (root / "radar/radar_ops.sqlite").exists()

    # 2. Apply consolidates and archives legacy DBs.
    backup_dir = tmp_path / "backup"
    applied = tool.run_apply(root=root, backup_dir=backup_dir, archive_stamp="test1", confirm_live_quiesced=True)
    assert applied["active_db_count"] == 3
    assert (root / "radar/radar_ops.sqlite").is_file()
    assert (root / "workspace/workspace_state.sqlite").is_file()
    assert not (root / "operator/bridge_card_updates.sqlite").exists()

    # 3. Post-cutover write blocks unsafe rollback until explicitly acknowledged.
    with sqlite3.connect(root / "workspace/workspace_state.sqlite") as db:
        db.execute("INSERT INTO watchlist VALUES ('ep_new_after_cutover', 'SKIP')")
    with pytest.raises(tool.ConsolidationError, match="ROLLBACK_BLOCKED_POST_CUTOVER_DELTA"):
        tool.run_rollback(root=root, backup_dir=backup_dir, allow_post_cutover_delta=False)
    assert (backup_dir / "post_cutover_delta.json").is_file()

    # 4. Rollback with explicit allowance restores legacy DBs cleanly.
    rolled = tool.run_rollback(root=root, backup_dir=backup_dir, allow_post_cutover_delta=True)
    assert "operator/bridge_card_updates.sqlite" in rolled["restored_files"]
    assert not (root / "radar/radar_ops.sqlite").exists()
    assert not (root / "workspace/workspace_state.sqlite").exists()
    assert (root / "operator/bridge_card_updates.sqlite").is_file()


@pytest.fixture
def rollback_case(tmp_path):
    tool = _load_module("infrastructure/runtime-foundation/consolidate_runtime_data.py", "consolidate_mod")
    root = tmp_path / "live"
    for rel in ("operator/bridge_outbox.sqlite", "radar/recurrence.sqlite", "workspace/feishu_ingress.sqlite"):
        db_path = root / rel
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO events VALUES (1)")
    backup_dir = tmp_path / "backup"
    tool.run_apply(root=root, backup_dir=backup_dir, archive_stamp="test")
    return tool, root, backup_dir


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("tampered", "ROLLBACK_SHA256_MISMATCH"),
        ("missing", "ROLLBACK_BACKUP_MISSING"),
        ("invalid_sqlite", "ROLLBACK_BACKUP_INTEGRITY_FAILED"),
        ("sidecar", "ROLLBACK_ACTIVE_SIDECARS_PRESENT"),
        ("empty_manifest", "ROLLBACK_MANIFEST_EMPTY"),
        ("malformed_entry", "ROLLBACK_MANIFEST_EMPTY"),
        ("staging_io", "injected staging failure"),
    ],
)
def test_rollback_failure_preserves_consolidated_dbs(rollback_case, monkeypatch, failure, error):
    tool, root, backup_dir = rollback_case
    before = {root / d.target_rel_path: tool.sha256_file(root / d.target_rel_path) for d in tool.DOMAINS}
    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    last_rel = max(manifest["backups"])
    last_backup = backup_dir / last_rel

    if failure == "tampered":
        with last_backup.open("r+b") as backup:
            first_byte = backup.read(1)
            backup.seek(0)
            backup.write(bytes([first_byte[0] ^ 1]))
    elif failure == "missing":
        last_backup.unlink()
    elif failure == "invalid_sqlite":
        last_backup.write_bytes(b"non-SQLite fixture" * 32)
        manifest["backups"][last_rel]["sha256"] = tool.sha256_file(last_backup)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif failure == "sidecar":
        (root / "radar/radar_ops.sqlite-wal").touch()
    elif failure == "empty_manifest":
        manifest_path.write_text('{"backups": {}}', encoding="utf-8")
    elif failure == "malformed_entry":
        manifest["backups"][last_rel] = []
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    else:
        copyfile = tool.shutil.copyfile

        def fail_last_copy(src, dst):
            if src == last_backup:
                dst.write_bytes(b"incomplete copy")
                raise OSError(error)
            return copyfile(src, dst)

        monkeypatch.setattr(tool.shutil, "copyfile", fail_last_copy)

    error_type = OSError if failure == "staging_io" else tool.ConsolidationError
    with pytest.raises(error_type, match=error):
        tool.run_rollback(root=root, backup_dir=backup_dir)

    for path, expected_sha in before.items():
        assert path.is_file()
        assert tool.sha256_file(path) == expected_sha
    assert list(root.rglob("*.rollback.tmp")) == []


def test_infrastructure_python_shebangs_are_executable():
    non_executable = []
    for path in (REPO / "infrastructure").rglob("*.py"):
        with path.open("rb") as script:
            has_shebang = script.read(2) == b"#!"
        if has_shebang and not (stat.S_IMODE(path.stat().st_mode) & 0o111):
            non_executable.append(str(path.relative_to(REPO)))
    assert not sorted(non_executable)
