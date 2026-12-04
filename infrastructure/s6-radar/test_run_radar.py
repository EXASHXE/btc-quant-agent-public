from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from unittest.mock import call, patch

import pytest

import check_hermes_rc2
import preflight_radar
import run_radar

CARD_IDS = ["a" * 64, "b" * 64, "c" * 64]
NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
DEFAULT_DEST = "oc_76abb4b61114d408b94248bd4d9e646a"
SCAN = {
    "stage": "S3_PLAN_A",
    "lane": "PERSONAL_PUBLIC_MARKET_GENUINE",
    "market_status": "EVALUATED",
    "retry": 0,
    "cards": 3,
    "card_ids": CARD_IDS,
}
SCAN_ARGS = [run_radar.BIN / "quant", "scan", "--live", "--stage", "S3_PLAN_A", "--yes"]

DEFAULT_CONFIG = {
    "transport_profile": {"mode": "EXPLICIT_LOCAL_PROXY", "proxy_uri": "http://127.0.0.1:7897"},
    "funding_weight_policy": {
        "provenance": "OWNER_EMPIRICAL_CONSERVATIVE_CAP",
        "assumed_debit_d": 5,
        "official_evidence_sha256": None,
        "owner_policy_note": "Personal conservative debit pending separately authorized S3 observation",
    },
    "budget": {
        "max_requests": 39,
        "max_weight": 240,
        "rolling_60s": {"requests": 39, "weight": 600},
        "headroom_weight": 20,
    },
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_valid_config(state_dir: Path, config_data: dict | None = None, *, mode: int = 0o600) -> tuple[Path, str]:
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    cfg = state_dir / "config.json"
    cfg.write_text(json.dumps(config_data or DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
    cfg.chmod(mode)
    return cfg, sha256_file(cfg)


def write_approval(
    path: Path,
    config_sha256: str,
    *,
    mode: int = 0o600,
    overrides: dict | None = None,
    drop_keys: tuple[str, ...] = (),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema": "QUANT_S6_OWNER_APPROVAL_V1",
        "cadence": "4h",
        "approved_destination": DEFAULT_DEST,
        "config_sha256": config_sha256,
        "valid_from_utc": (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_until_utc": (NOW + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "revoked": False,
        "approved_by": "owner",
    }
    if overrides:
        payload.update(overrides)
    for k in drop_keys:
        payload.pop(k, None)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def write_timer_unit(path: Path, on_calendar: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[Unit]\nDescription=Test Timer\n\n[Timer]\n"
        f"OnCalendar={on_calendar}\nPersistent=false\nUnit=quant-s6-radar.service\n",
        encoding="utf-8",
    )
    path.chmod(0o644)
    return path


def reply(payload: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")


def delivery_args(card_id: str, dest: str = DEFAULT_DEST) -> list[object]:
    return [
        run_radar.BIN / "quant-bridge",
        "send",
        "--state",
        run_radar.STATE,
        "--card-id",
        card_id,
        "--live-feishu",
        "--expected-receive-id",
        dest,
    ]


def make_ledger_db(
    path: Path,
    *,
    permanent_stop: int | None = None,
    cooldown: list | None = None,
    venue_limits: dict | None = None,
    origin: str = "PERSONAL_TRANSPORT_V3",
    debits: list[tuple[int, str, int, int]] = (),
    boot: str = "boot-test-1",
) -> None:
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    try:
        db.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, scope_sha TEXT NOT NULL,
                stage TEXT NOT NULL, origin TEXT NOT NULL, scope TEXT NOT NULL,
                started_ms INTEGER NOT NULL, state TEXT NOT NULL, issue TEXT
            );
            CREATE TABLE debits (
                id INTEGER PRIMARY KEY, scan INTEGER NOT NULL REFERENCES runs(id),
                route TEXT NOT NULL, request TEXT NOT NULL, weight INTEGER NOT NULL,
                family TEXT, boot TEXT NOT NULL, wall INTEGER NOT NULL, mono INTEGER NOT NULL,
                wire_started INTEGER NOT NULL DEFAULT 0, response TEXT, raw BLOB
            );
            """
        )
        db.execute(f"PRAGMA application_id={preflight_radar.LEDGER_APP_ID}")
        db.execute("PRAGMA user_version=1")
        if venue_limits is not None:
            db.execute("INSERT INTO settings VALUES ('venue_limits', ?)", (json.dumps(venue_limits),))
        if permanent_stop is not None:
            db.execute("INSERT INTO settings VALUES ('permanent_stop', ?)", (json.dumps(permanent_stop),))
        if cooldown is not None:
            db.execute("INSERT INTO settings VALUES ('cooldown', ?)", (json.dumps(cooldown),))
        db.execute(
            "INSERT INTO runs(id, run_id, scope_sha, stage, origin, scope, started_ms, state) "
            "VALUES (1, 'run-1', '0', 'S3_PLAN_A', ?, '{}', 1000, 'COMPLETE')",
            (origin,),
        )
        for weight, d_boot, wall_ms, mono_ms in debits:
            db.execute(
                "INSERT INTO debits(scan, route, request, weight, boot, wall, mono) "
                "VALUES (1, '/fapi/v1/time', '{}', ?, ?, ?, ?)",
                (weight, d_boot, wall_ms, mono_ms),
            )
        db.commit()
    finally:
        db.close()
    path.chmod(0o600)


def make_outbox_db(path: Path, states: list[tuple[str, str, str | None]]) -> None:
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute(
            """
            CREATE TABLE delivery_events (
                seq INTEGER PRIMARY KEY,
                card_id TEXT NOT NULL,
                receive_id TEXT NOT NULL,
                card_digest TEXT NOT NULL,
                state TEXT NOT NULL,
                time_ms INTEGER NOT NULL,
                message_id TEXT
            )
            """
        )
        db.execute(f"PRAGMA application_id={preflight_radar.OUTBOX_APP_ID}")
        db.execute("PRAGMA user_version=1")
        for card_id, state, msg_id in states:
            db.execute(
                "INSERT INTO delivery_events(card_id, receive_id, card_digest, state, time_ms, message_id) "
                "VALUES (?, 'oc_76abb4b61114d408b94248bd4d9e646a', 'dig', ?, 1700000000000, ?)",
                (card_id, state, msg_id),
            )
        db.commit()
    finally:
        db.close()
    path.chmod(0o600)


def make_decision_db(path: Path) -> None:
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE identity (policy TEXT NOT NULL)")
        db.execute(f"PRAGMA application_id={preflight_radar.DECISION_APP_ID}")
        db.execute("PRAGMA user_version=1")
        db.commit()
    finally:
        db.close()
    path.chmod(0o600)


@pytest.fixture
def radar_env(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    cfg_path, cfg_sha = write_valid_config(state_dir)
    approval_dir = tmp_path / "etc_s6"
    approval_dir.mkdir(mode=0o700)
    approval_path = approval_dir / "owner-approved"
    timer_path = write_timer_unit(tmp_path / "systemd/quant-s6-radar.timer", run_radar.CADENCE_ONCALENDAR["4h"])

    monkeypatch.setattr(run_radar, "APPROVAL", approval_path)
    monkeypatch.setattr(run_radar, "CONFIG", cfg_path)
    monkeypatch.setattr(run_radar, "EXPECTED_APPROVAL_UID", os.geteuid())
    for k in list(os.environ):
        if k.upper() in run_radar.FORBIDDEN_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)

    with patch.object(run_radar.subprocess, "run") as execute:
        yield {
            "tmp_path": tmp_path,
            "state_dir": state_dir,
            "config_path": cfg_path,
            "config_sha256": cfg_sha,
            "approval_dir": approval_dir,
            "approval_path": approval_path,
            "timer_path": timer_path,
            "execute": execute,
        }


# ---------------------------------------------------------------------------
# S6-F01: Structured Owner Authorization & Fail-Closed Validation
# ---------------------------------------------------------------------------


def test_inactive_approval_blocks_every_command(radar_env):
    with pytest.raises(run_radar.ApprovalError, match="Owner approval"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


def test_empty_bare_marker_fails_closed(radar_env):
    radar_env["approval_path"].write_bytes(b"")
    radar_env["approval_path"].chmod(0o600)
    with pytest.raises(run_radar.ApprovalError, match="empty"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize(
    "raw_text",
    [
        "{not-json",
        "[]",
        '{"cadence": "4h", "cadence": "1h"}',
        '{"cadence": "4h", "approved_destination": "oc_1", "config_sha256": "' + "a" * 64 + '", '
        '"valid_from_utc": "2026-11-26T00:00:00Z", "valid_until_utc": "2026-11-27T00:00:00Z", "revoked": false, "extra": NaN}',
    ],
)
def test_malformed_or_non_strict_json_fails_closed(radar_env, raw_text):
    radar_env["approval_path"].write_text(raw_text, encoding="utf-8")
    radar_env["approval_path"].chmod(0o600)
    with pytest.raises(run_radar.ApprovalError):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


def test_missing_and_unknown_approval_keys_fail_closed(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], drop_keys=("revoked",))
    with pytest.raises(run_radar.ApprovalError, match="schema mismatch"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"app_secret": "leak"})
    with pytest.raises(run_radar.ApprovalError, match="schema mismatch"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize("bad_mode", [0o660, 0o602, 0o666, 0o700])
def test_wrong_file_permissions_fail_closed(radar_env, bad_mode):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], mode=bad_mode)
    with pytest.raises(run_radar.ApprovalError, match="permissions"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


def test_symlink_and_wrong_owner_and_writable_parent_fail_closed(radar_env):
    real_file = radar_env["tmp_path"] / "real.json"
    write_approval(real_file, radar_env["config_sha256"], mode=0o600)
    radar_env["approval_path"].symlink_to(real_file)
    with pytest.raises(run_radar.ApprovalError):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    radar_env["approval_path"].unlink()
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], mode=0o600)
    with pytest.raises(run_radar.ApprovalError, match="owner uid"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW, expected_uid=os.geteuid() + 1)

    radar_env["approval_dir"].chmod(0o775)
    try:
        with pytest.raises(run_radar.ApprovalError, match="parent directory permissions"):
            run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    finally:
        radar_env["approval_dir"].chmod(0o700)
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize("bad_cadence", ["15m", "24h", "", 4, None])
def test_invalid_cadence_fails_closed(radar_env, bad_cadence):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": bad_cadence})
    with pytest.raises(run_radar.ApprovalError, match="cadence"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize("bad_dest", ["", "chat with space", "cli_a9b8c7d6", "sk-secret", "token_value", "https://open.feishu.cn"])
def test_invalid_or_secret_like_destination_fails_closed(radar_env, bad_dest):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"approved_destination": bad_dest})
    with pytest.raises(run_radar.ApprovalError, match="approved_destination"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize("revoked_val", [True, 0, "false", None])
def test_revoked_or_non_boolean_revoked_fails_closed(radar_env, revoked_val):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"revoked": revoked_val})
    with pytest.raises(run_radar.ApprovalError, match="revoked"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


def test_expired_future_and_non_utc_windows_fail_closed(radar_env):
    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={"valid_from_utc": "2026-11-26T00:00:00Z", "valid_until_utc": "2026-11-26T12:00:00Z"},
    )
    with pytest.raises(run_radar.ApprovalError, match="expired"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={"valid_from_utc": "2026-11-26T12:00:01Z", "valid_until_utc": "2026-11-27T00:00:00Z"},
    )
    with pytest.raises(run_radar.ApprovalError, match="not yet active"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={"valid_from_utc": "2026-11-26T12:00:00Z", "valid_until_utc": "2026-11-26T12:00:00Z"},
    )
    with pytest.raises(run_radar.ApprovalError, match="strictly earlier"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={"valid_until_utc": "2026-11-27T00:00:00+08:00"},
    )
    with pytest.raises(run_radar.ApprovalError, match="UTC"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


def test_config_sha256_mismatch_and_missing_config_fail_closed(radar_env):
    write_approval(radar_env["approval_path"], "f" * 64)
    with pytest.raises(run_radar.ApprovalError, match="config_sha256 mismatch"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    radar_env["config_path"].unlink()
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    with pytest.raises(run_radar.ApprovalError, match="Personal config missing"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    assert not radar_env["config_path"].exists()
    radar_env["execute"].assert_not_called()


@pytest.mark.parametrize("env_key", ["QUANT_LIVE", "QUANT_YES", "B5_ENABLED", "SSLKEYLOGFILE"])
def test_hostile_environment_switches_fail_closed(radar_env, monkeypatch, env_key):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    monkeypatch.setenv(env_key, "1")
    with pytest.raises(RuntimeError, match="Forbidden environment variable"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    radar_env["execute"].assert_not_called()


# ---------------------------------------------------------------------------
# S6-F06: Cadence Binding, Destination Binding, & Inter-Stage Re-Validation
# ---------------------------------------------------------------------------


def test_s6_f06_cadence_mismatch_counterexamples_block_before_scan(radar_env):
    with pytest.raises(run_radar.ApprovalError, match="cadence binding"):
        run_radar.run(manual_field_run=True, now=NOW)

    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    with pytest.raises(run_radar.ApprovalError, match="does not match expected cadence"):
        run_radar.run(expected_cadence="1h", manual_field_run=True, now=NOW)

    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "1h"})
    with pytest.raises(run_radar.ApprovalError, match="does not match expected cadence"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)

    timer_1h = write_timer_unit(radar_env["tmp_path"] / "t1h.timer", run_radar.CADENCE_ONCALENDAR["1h"])
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    with pytest.raises(run_radar.ApprovalError, match="disagrees with expected cadence"):
        run_radar.run(expected_cadence="4h", timer_unit_path=timer_1h, verify_systemd_timer=True, now=NOW)

    timer_unrendered = write_timer_unit(radar_env["tmp_path"] / "tunrendered.timer", "@CADENCE_ONCALENDAR@")
    with pytest.raises(run_radar.ApprovalError, match="unrendered"):
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=timer_unrendered,
            verify_systemd_timer=True,
            now=NOW,
        )

    radar_env["execute"].assert_not_called()


def test_s6_f06_destination_mismatch_real_bridge_blocks_before_http_or_outbox(radar_env, monkeypatch):
    from quant_agent_bridge import feishu_sender
    from quant_agent_bridge.facade import AgentFacade, BridgeError
    from quant_agent_bridge.feishu_sender import FeishuSender
    from quant_core.engine_v1 import base_card
    from quant_core.journal import Journal
    from quant_core.model import DEFAULT_POLICY, digest

    state_dir = radar_env["state_dir"]
    journal = Journal(state_dir / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    stamp = 1_735_689_720_000
    card_ids = []
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        receipt = {
            "source_lane": "PERSONAL_PUBLIC_MARKET_GENUINE",
            "source_published_venue_ms": stamp,
            "source_origin": "PERSONAL_TRANSPORT_V3",
            "source_publication_sha256": "a" * 64,
            "source_scan_id": 1,
            "source_lineage": "b" * 64,
        }
        card = base_card(
            sym,
            stamp,
            receipt,
            card_id=digest([sym, stamp, "NO_SETUP"]),
            evidence="PERSONAL_PUBLIC_MARKET_GENUINE",
            market_status="NO_SETUP",
            policy=DEFAULT_POLICY.data(),
            plan=None,
            reasons=["FIRST"],
            card_context={
                "quote": {"age_ms": 1000, "values": {"bidPrice": "99", "askPrice": "100"}},
                "mark": {"age_ms": 1000, "values": {"markPrice": "99.5", "lastFundingRate": "0"}},
            },
            features_view={"background_1d": {"tone": "ABOVE_EMA"}, "regime_4h": {"state": "UP"}},
        )
        with journal.connect(write=True) as db:
            published = journal.publish(db, card, [("PUBLICATION", {"evaluated_venue_ms": stamp, "status": "NO_SETUP"})])
        card_ids.append(published["card_id"])

    feishu_cfg = state_dir / "feishu.json"
    feishu_cfg.write_text(
        json.dumps({
            "app_id": "cli_test",
            "app_secret": "fixture-secret",
            "receive_id": "oc_actual_destination_B",
            "receive_id_type": "chat_id",
        }),
        encoding="utf-8",
    )
    feishu_cfg.chmod(0o600)

    def forbidden_http(*_args, **_kwargs):
        raise AssertionError("HTTP network call reached despite destination mismatch")

    monkeypatch.setattr(feishu_sender, "post_json", forbidden_http)
    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={"approved_destination": "oc_approved_destination_A"},
    )

    def dispatch_subproc(cmd, **_kwargs):
        cmd_str = [str(x) for x in cmd]
        if Path(cmd_str[0]).name == "quant":
            return reply({**SCAN, "card_ids": card_ids})
        assert "--expected-receive-id" in cmd_str
        expected_dest = cmd_str[cmd_str.index("--expected-receive-id") + 1]
        cid = cmd_str[cmd_str.index("--card-id") + 1]
        try:
            res = FeishuSender(AgentFacade(state_dir)).send(
                cid, live_feishu=True, expected_receive_id=expected_dest
            )
            return reply(res)
        except BridgeError as exc:
            raise subprocess.CalledProcessError(2, cmd, stderr=json.dumps({"error": exc.code})) from exc

    radar_env["execute"].side_effect = dispatch_subproc
    systemd_ok = lambda cmd: subprocess.CompletedProcess(
        cmd, 0, stdout=_systemctl_timer_output(fragment_path=radar_env["timer_path"]), stderr=""
    )
    with pytest.raises(run_radar.PartialDeliveryError, match="FEISHU_DESTINATION_MISMATCH") as exc_info:
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=radar_env["timer_path"],
            verify_systemd_timer=True,
            systemd_runner=systemd_ok,
            now=NOW,
        )
    assert exc_info.value.delivered_card_ids == ()
    assert exc_info.value.failed_card_id == card_ids[0]
    assert exc_info.value.unattempted_card_ids == tuple(card_ids[1:])
    assert radar_env["execute"].call_count == 2
    assert not (state_dir / "bridge_outbox.sqlite").exists()


def test_s6_f06_config_modified_between_scan_and_delivery_halts_fail_closed(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])

    def mutate_config_during_scan(cmd, **_kwargs):
        assert Path(str(cmd[0])).name == "quant"
        # Mutate config.json after scan succeeds, before card 0 delivery.
        mutated = json.loads(json.dumps(DEFAULT_CONFIG))
        mutated["budget"]["headroom_weight"] = 25
        radar_env["config_path"].write_text(json.dumps(mutated, indent=2) + "\n", encoding="utf-8")
        return reply(SCAN)

    radar_env["execute"].side_effect = mutate_config_during_scan
    with pytest.raises(run_radar.PartialDeliveryError, match="config_sha256 mismatch") as exc_info:
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    err = exc_info.value
    assert err.delivered_card_ids == ()
    assert err.failed_card_id == CARD_IDS[0]
    assert err.unattempted_card_ids == (CARD_IDS[1], CARD_IDS[2])
    assert radar_env["execute"].call_count == 1


def test_s6_f06_revoked_between_cards_halts_without_retrying_or_continuing(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])

    def deliver_and_revoke(cmd, **_kwargs):
        if Path(str(cmd[0])).name == "quant":
            return reply(SCAN)
        # Card 0 succeeds, then Owner revokes before card 1 is attempted.
        write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"revoked": True})
        return reply({"card_id": CARD_IDS[0], "status": "SENT"})

    radar_env["execute"].side_effect = deliver_and_revoke
    with pytest.raises(run_radar.PartialDeliveryError, match="revoked") as exc_info:
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    err = exc_info.value
    assert err.delivered_card_ids == (CARD_IDS[0],)
    assert err.failed_card_id == CARD_IDS[1]
    assert err.unattempted_card_ids == (CARD_IDS[2],)
    assert radar_env["execute"].call_count == 2


def test_s6_f06_expired_between_scan_and_delivery_halts_fail_closed(radar_env):
    write_approval(
        radar_env["approval_path"],
        radar_env["config_sha256"],
        overrides={
            "valid_from_utc": "2026-11-26T11:00:00Z",
            "valid_until_utc": "2026-11-26T12:00:05Z",
        },
    )
    ticks = iter([
        datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 26, 12, 0, 1, tzinfo=timezone.utc),
        datetime(2026, 11, 26, 12, 0, 6, tzinfo=timezone.utc),
    ])
    radar_env["execute"].side_effect = [
        reply(SCAN),
        reply({"card_id": CARD_IDS[0], "status": "SENT"}),
    ]
    with pytest.raises(run_radar.PartialDeliveryError, match="expired") as exc_info:
        run_radar.run(expected_cadence="4h", manual_field_run=True, clock=lambda: next(ticks))
    err = exc_info.value
    assert err.delivered_card_ids == (CARD_IDS[0],)
    assert err.failed_card_id == CARD_IDS[1]
    assert err.unattempted_card_ids == (CARD_IDS[2],)
    assert radar_env["execute"].call_count == 2


# ---------------------------------------------------------------------------
# S6-F01 / S6-F05: Scan & Partial Delivery Fail-Closed Behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error", ["STICKY_VENUE_STOP", "VENUE_COOLDOWN"])
def test_scan_failure_never_retries_or_sends(radar_env, error):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    execute = radar_env["execute"]
    execute.side_effect = subprocess.CalledProcessError(2, SCAN_ARGS, stderr=error)
    with pytest.raises(subprocess.CalledProcessError):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    execute.assert_called_once_with(SCAN_ARGS, check=True, stdout=subprocess.PIPE, text=True)


@pytest.mark.parametrize(
    "override",
    [
        {"lane": "SYNTHETIC_QA_ONLY"},
        {"retry": 1},
        {"card_ids": [CARD_IDS[0]] * 3},
        {"card_ids": ["--live-feishu", *CARD_IDS[1:]]},
    ],
)
def test_rejects_invalid_scan_output(radar_env, override):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    execute = radar_env["execute"]
    execute.return_value = reply(SCAN | override)
    with pytest.raises(ValueError, match="three distinct genuine card IDs"):
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    assert execute.call_count == 1


@pytest.mark.parametrize("cadence", ["4h", "1h"])
def test_delivers_only_cards_from_the_current_scan(radar_env, cadence):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": cadence})
    timer_path = write_timer_unit(
        radar_env["tmp_path"] / f"timer-{cadence}.timer", run_radar.CADENCE_ONCALENDAR[cadence]
    )
    systemd_ok = lambda cmd: subprocess.CompletedProcess(
        cmd,
        0,
        stdout=_systemctl_timer_output(fragment_path=timer_path, on_calendar=run_radar.CADENCE_ONCALENDAR[cadence]),
        stderr="",
    )
    execute = radar_env["execute"]
    statuses = ["SENT", "ALREADY_SENT", "SENT"]
    execute.side_effect = [
        reply(SCAN),
        *(reply({"card_id": card_id, "status": status}) for card_id, status in zip(CARD_IDS, statuses, strict=True)),
    ]
    summary = run_radar.run(
        expected_cadence=cadence,
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        systemd_runner=systemd_ok,
        now=NOW,
    )
    assert summary["cadence"] == cadence
    assert summary["delivered"] == CARD_IDS
    assert execute.call_args_list == [
        call(args, check=True, stdout=subprocess.PIPE, text=True)
        for args in [SCAN_ARGS, *map(delivery_args, CARD_IDS)]
    ]


@pytest.mark.parametrize("status", ["FAILED", "UNKNOWN_DELIVERY"])
def test_stops_on_first_unacknowledged_delivery_without_retry(radar_env, status):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    execute = radar_env["execute"]
    execute.side_effect = [reply(SCAN), reply({"card_id": CARD_IDS[0], "status": status})]
    with pytest.raises(run_radar.PartialDeliveryError) as exc_info:
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    err = exc_info.value
    assert err.failed_card_id == CARD_IDS[0]
    assert err.delivered_card_ids == ()
    assert err.unattempted_card_ids == (CARD_IDS[1], CARD_IDS[2])
    assert execute.call_count == 2


def test_partial_delivery_mid_batch_halts_before_third_card(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"])
    execute = radar_env["execute"]
    execute.side_effect = [
        reply(SCAN),
        reply({"card_id": CARD_IDS[0], "status": "SENT"}),
        subprocess.CalledProcessError(2, delivery_args(CARD_IDS[1]), stderr="UNKNOWN_DELIVERY"),
    ]
    with pytest.raises(run_radar.PartialDeliveryError, match="never clear the outbox") as exc_info:
        run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    err = exc_info.value
    assert err.delivered_card_ids == (CARD_IDS[0],)
    assert err.failed_card_id == CARD_IDS[1]
    assert err.unattempted_card_ids == (CARD_IDS[2],)
    assert execute.call_count == 3


# ---------------------------------------------------------------------------
# S6-F02: Offline Read-Only Preflight Validator
# ---------------------------------------------------------------------------


def _make_fake_venv(venv_dir: Path, *, versions: dict[str, str] | None = None) -> Path:
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("quant", "quant-bridge", "python"):
        exe = bin_dir / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
    return venv_dir


def _mock_preflight_runner(
    *,
    retry: int = 0,
    routes: list[str] | None = None,
    versions: dict[str, str] | None = None,
    supports_expected_receive_id: bool = True,
):
    calls: list[list[str]] = []
    vers = versions or {
        "quant-transport": "1.0.0rc2",
        "quant-core": "1.0.0rc2",
        "quant-agent-bridge": "1.0.0rc2",
        "quant-research": "1.0.0rc2",
    }
    planned_routes = routes if routes is not None else (["/fapi/v1/time"] * 39)

    def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        assert "--live" not in cmd
        assert "--yes" not in cmd
        assert "--live-feishu" not in cmd
        if cmd[1:] == ["send", "--help"]:
            out = "usage: quant-bridge send [--expected-receive-id ID]\n" if supports_expected_receive_id else "usage: quant-bridge send\n"
            return subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        if cmd[1:] == ["doctor"]:
            return reply({"mode": "OFFLINE", "unsigned_get_routes": 10, "timing": {"retry": retry}})
        if cmd[1:3] == ["scan", "--stage"]:
            return reply(
                {
                    "mode": "OFFLINE_REHEARSAL",
                    "stage": cmd[3],
                    "planned_gets": len(planned_routes),
                    "attempts": 0,
                    "retry": 0,
                    "routes": planned_routes,
                }
            )
        if "-c" in cmd:
            return reply({"distributions": vers, "bridge_version": vers.get("quant-agent-bridge")})
        raise AssertionError(f"Unexpected preflight command: {cmd}")

    return _run, calls


def test_preflight_passes_and_never_mutates_sqlite(tmp_path: Path, monkeypatch):
    for k in list(os.environ):
        if k.upper() in preflight_radar.FORBIDDEN_LIVE_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)

    state_dir = tmp_path / "state"
    _, cfg_sha = write_valid_config(state_dir)
    evidence_db = state_dir / "market_evidence.sqlite"
    decision_db = state_dir / "decision.sqlite"
    outbox_db = state_dir / "bridge_outbox.sqlite"
    wall_ms = int(NOW.timestamp() * 1000)
    make_ledger_db(
        evidence_db,
        venue_limits={"60000": 2400},
        debits=[(1, "boot-1", wall_ms - 90_000, 5_000)],
        boot="boot-1",
    )
    make_decision_db(decision_db)
    make_outbox_db(outbox_db, [(CARD_IDS[0], "ATTEMPTED", None), (CARD_IDS[0], "PROVIDER_ACK", "om_1")])
    before_hashes = {p.name: sha256_file(p) for p in (evidence_db, decision_db, outbox_db)}

    venv_dir = _make_fake_venv(tmp_path / "venv")
    approval_path = tmp_path / "etc" / "owner-approved"
    approval_path.parent.mkdir(mode=0o700)
    timer_path = write_timer_unit(tmp_path / "quant-s6-radar.timer", run_radar.CADENCE_ONCALENDAR["4h"])
    runner, calls = _mock_preflight_runner()

    report_4a = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=approval_path,
        require_approval=False,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="boot-1",
        wall_ms=wall_ms,
        mono_ms=100_000,
        runner=runner,
    )
    assert report_4a["ok"] is True
    assert report_4a["checks"]["owner_approval"]["state"] == "ABSENT_STAGE4A_INACTIVE"
    assert report_4a["checks"]["personal_config"]["config_sha256"] == cfg_sha
    assert report_4a["checks"]["layer1_scope"]["bridge_supports_expected_receive_id"] is True
    assert len(calls) == 4

    write_approval(approval_path, cfg_sha)
    def combined_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "systemctl":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_systemctl_timer_output(fragment_path=timer_path), stderr=""
            )
        return runner(cmd)

    report_4b = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=approval_path,
        require_approval=True,
        expected_cadence="4h",
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="boot-1",
        wall_ms=wall_ms,
        mono_ms=100_000,
        runner=combined_runner,
    )
    assert report_4b["ok"] is True
    assert report_4b["systemd_timer_verified"] is True
    assert report_4b["checks"]["owner_approval"]["state"] == "ACTIVE_APPROVED"
    assert report_4b["checks"]["owner_approval"]["timer_cadence"] == "4h"
    after_hashes = {p.name: sha256_file(p) for p in (evidence_db, decision_db, outbox_db)}
    assert before_hashes == after_hashes


def test_preflight_checks_bridge_destination_binding_and_cadence_binding(tmp_path: Path, monkeypatch):
    for k in list(os.environ):
        if k.upper() in preflight_radar.FORBIDDEN_LIVE_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)
    state_dir = tmp_path / "state"
    _, cfg_sha = write_valid_config(state_dir)
    venv_dir = _make_fake_venv(tmp_path / "venv")
    approval_path = tmp_path / "etc/owner-approved"
    approval_path.parent.mkdir(mode=0o700)
    write_approval(approval_path, cfg_sha, overrides={"cadence": "4h"})
    timer_1h = write_timer_unit(tmp_path / "t1h.timer", run_radar.CADENCE_ONCALENDAR["1h"])

    runner_no_dest, _ = _mock_preflight_runner(supports_expected_receive_id=False)
    r_stage4a = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=tmp_path / "absent",
        require_approval=False,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=runner_no_dest,
    )
    assert r_stage4a["ok"] is True
    assert r_stage4a["checks"]["layer1_scope"]["bridge_supports_expected_receive_id"] is False
    assert r_stage4a["checks"]["layer1_scope"]["warnings"]

    r_stage4b_missing_cli = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=approval_path,
        require_approval=True,
        expected_cadence="4h",
        manual_field_run=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=runner_no_dest,
    )
    assert r_stage4b_missing_cli["ok"] is False
    assert r_stage4b_missing_cli["checks"]["layer1_scope"]["status"] == "FAIL"

    runner_ok, _ = _mock_preflight_runner(supports_expected_receive_id=True)
    r_mode_unspecified = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=approval_path,
        require_approval=True,
        expected_cadence="4h",
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=runner_ok,
    )
    assert r_mode_unspecified["ok"] is False
    assert r_mode_unspecified["checks"]["owner_approval"]["state"] == "EXECUTION_MODE_UNSPECIFIED"

    r_cadence_mismatch = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=approval_path,
        require_approval=True,
        expected_cadence="4h",
        timer_unit_path=timer_1h,
        verify_systemd_timer=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=runner_ok,
    )
    assert r_cadence_mismatch["ok"] is False
    assert r_cadence_mismatch["checks"]["owner_approval"]["state"] == "CADENCE_MISMATCH"


def test_preflight_uncreated_dbs_remain_absent(tmp_path: Path, monkeypatch):
    for k in list(os.environ):
        if k.upper() in preflight_radar.FORBIDDEN_LIVE_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)
    state_dir = tmp_path / "state"
    write_valid_config(state_dir)
    venv_dir = _make_fake_venv(tmp_path / "venv")
    runner, _ = _mock_preflight_runner()

    report = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=tmp_path / "missing-approval",
        require_approval=False,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="boot-1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=runner,
    )
    assert report["ok"] is True
    assert report["checks"]["budget_and_headroom"]["ledger"]["state"] == "INITIAL_UNCREATED"
    assert not (state_dir / "market_evidence.sqlite").exists()
    assert not (state_dir / "bridge_outbox.sqlite").exists()


def test_preflight_rejects_bad_config_perms_and_proxy_conflict(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    write_valid_config(state_dir, mode=0o644)
    venv_dir = _make_fake_venv(tmp_path / "venv")
    runner, _ = _mock_preflight_runner()

    r1 = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=tmp_path / "absent",
        now=NOW,
        expected_uid=os.geteuid(),
        runner=runner,
    )
    assert r1["ok"] is False
    assert r1["checks"]["personal_config"]["status"] == "FAIL"

    write_valid_config(state_dir, mode=0o600)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    r2 = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=tmp_path / "absent",
        now=NOW,
        expected_uid=os.geteuid(),
        runner=runner,
    )
    assert r2["ok"] is False
    assert any("Ambient proxy conflict" in e for e in r2["checks"]["personal_config"]["errors"])


def test_preflight_rejects_stop_cooldown_headroom_lineage_and_outbox(tmp_path: Path, monkeypatch):
    for k in list(os.environ):
        if k.upper() in preflight_radar.FORBIDDEN_LIVE_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)
    state_dir = tmp_path / "state"
    write_valid_config(state_dir)
    venv_dir = _make_fake_venv(tmp_path / "venv")
    runner, _ = _mock_preflight_runner()
    wall_ms = int(NOW.timestamp() * 1000)

    ev = state_dir / "market_evidence.sqlite"
    make_ledger_db(ev, permanent_stop=451, venue_limits={"60000": 2400}, boot="b1")
    r_stop = preflight_radar.run_preflight(
        state_dir=state_dir, venv_dir=venv_dir, approval_path=tmp_path / "a",
        now=NOW, expected_uid=os.geteuid(), boot="b1", wall_ms=wall_ms, mono_ms=50_000, runner=runner,
    )
    assert r_stop["ok"] is False
    assert any("STICKY_VENUE_STOP" in e for e in r_stop["checks"]["budget_and_headroom"]["errors"])

    make_ledger_db(ev, cooldown=[wall_ms + 60_000, "b1", 110_000, wall_ms], venue_limits={"60000": 2400}, boot="b1")
    r_cd = preflight_radar.run_preflight(
        state_dir=state_dir, venv_dir=venv_dir, approval_path=tmp_path / "a",
        now=NOW, expected_uid=os.geteuid(), boot="b1", wall_ms=wall_ms, mono_ms=50_000, runner=runner,
    )
    assert r_cd["ok"] is False
    assert any("VENUE_COOLDOWN" in e for e in r_cd["checks"]["budget_and_headroom"]["errors"])

    make_ledger_db(
        ev,
        venue_limits={"60000": 2400},
        debits=[(550, "b1", wall_ms - 10_000, 40_000)],
        boot="b1",
    )
    r_headroom = preflight_radar.run_preflight(
        state_dir=state_dir, venv_dir=venv_dir, approval_path=tmp_path / "a",
        now=NOW, expected_uid=os.geteuid(), boot="b1", wall_ms=wall_ms, mono_ms=50_000, runner=runner,
    )
    assert r_headroom["ok"] is False
    assert any("ROLLING_WEIGHT_CAP" in e for e in r_headroom["checks"]["budget_and_headroom"]["errors"])
    assert any("ROLLING_REQUEST_CAP" in e for e in r_headroom["checks"]["budget_and_headroom"]["errors"])

    make_ledger_db(ev, origin="OFFLINE_FIXTURE_V2", venue_limits={"60000": 2400}, boot="b1")
    r_lineage = preflight_radar.run_preflight(
        state_dir=state_dir, venv_dir=venv_dir, approval_path=tmp_path / "a",
        now=NOW, expected_uid=os.geteuid(), boot="b1", wall_ms=wall_ms, mono_ms=50_000, runner=runner,
    )
    assert r_lineage["ok"] is False
    assert any("SOURCE_LINEAGE_CONFLICT" in e for e in r_lineage["checks"]["budget_and_headroom"]["errors"])

    make_ledger_db(ev, venue_limits={"60000": 2400}, boot="b1")
    ob = state_dir / "bridge_outbox.sqlite"
    make_outbox_db(ob, [(CARD_IDS[0], "ATTEMPTED", None), (CARD_IDS[0], "UNKNOWN_DELIVERY", None)])
    r_outbox = preflight_radar.run_preflight(
        state_dir=state_dir, venv_dir=venv_dir, approval_path=tmp_path / "a",
        now=NOW, expected_uid=os.geteuid(), boot="b1", wall_ms=wall_ms, mono_ms=50_000, runner=runner,
    )
    assert r_outbox["ok"] is False
    assert any("UNRESOLVED_OUTBOX_DELIVERY" in e for e in r_outbox["checks"]["budget_and_headroom"]["errors"])


@pytest.mark.parametrize("wrong_version", ["0.8.0", "1.0.0rc1"])
def test_preflight_rejects_wrong_cli_version_bad_doctor_and_missing_required_approval(
    tmp_path: Path, monkeypatch, wrong_version: str,
):
    for k in list(os.environ):
        if k.upper() in preflight_radar.FORBIDDEN_LIVE_ENV_KEYS or k.upper() in preflight_radar.PROXY_ENV_KEYS:
            monkeypatch.delenv(k, raising=False)
    state_dir = tmp_path / "state"
    write_valid_config(state_dir)
    venv_dir = _make_fake_venv(tmp_path / "venv")
    bad_runner, _ = _mock_preflight_runner(
        retry=1,
        versions={
            "quant-transport": wrong_version,
            "quant-core": "1.0.0rc2",
            "quant-agent-bridge": "1.0.0rc2",
            "quant-research": "1.0.0rc2",
        },
    )
    report = preflight_radar.run_preflight(
        state_dir=state_dir,
        venv_dir=venv_dir,
        approval_path=tmp_path / "missing-approval",
        require_approval=True,
        expected_cadence="4h",
        manual_field_run=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=bad_runner,
    )
    assert report["ok"] is False
    assert report["checks"]["layer1_scope"]["status"] == "FAIL"
    assert report["checks"]["rc2_cli_versions"]["status"] == "FAIL"
    assert report["checks"]["owner_approval"]["status"] == "FAIL"


# ---------------------------------------------------------------------------
# S6-F04 & S6-F07: Read-Only Hermes RC2 Runtime Proof Semantics
# ---------------------------------------------------------------------------


def _setup_hermes_fixture(
    tmp_path: Path,
    *,
    dist_version: str = "1.0.0rc2",
    plugin_version: str = "0.8.0",
    pkg_mtime: int = 2_000_000_000,
    proc_started_ticks: int = 200_000,
    btime: int = 1_999_999_000,
    pyc_stale: bool = False,
    broken_symlink: bool = False,
    include_proc_stat: bool = True,
):
    venv_dir = tmp_path / "venv"
    sp = venv_dir / "lib/python3.12/site-packages"
    sp.mkdir(parents=True)
    for dist_name, pkg_name in zip(check_hermes_rc2.DISTS, check_hermes_rc2.PACKAGES, strict=True):
        pkg_dir = sp / pkg_name
        pkg_dir.mkdir(parents=True)
        init_py = pkg_dir / "__init__.py"
        init_py.write_text(f'"""pkg"""\n__version__ = "{dist_version}"\n', encoding="utf-8")
        os.utime(init_py, (pkg_mtime, pkg_mtime))
        pycache = pkg_dir / "__pycache__"
        pycache.mkdir()
        st = init_py.stat()
        pyc_mtime = (int(st.st_mtime) - 5000) if pyc_stale else int(st.st_mtime)
        pyc_size = (st.st_size - 3) if pyc_stale else st.st_size
        hdr = struct.pack("<4sIII", b"\x00\x00\x0d\x0a", 0, pyc_mtime & 0xFFFFFFFF, pyc_size & 0xFFFFFFFF)
        (pycache / "__init__.cpython-314.pyc").write_bytes(hdr + b"\x00" * 16)

        dist_info = sp / f"{dist_name.replace('-', '_')}-{dist_version}.dist-info"
        dist_info.mkdir()
        meta = dist_info / "METADATA"
        meta.write_text(f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {dist_version}\n", encoding="utf-8")
        os.utime(meta, (pkg_mtime, pkg_mtime))

    plugin_dir = tmp_path / "quant-s5"
    (plugin_dir / "quant_lib").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(f'name: quant-s5\nversion: "{plugin_version}"\n', encoding="utf-8")
    for pkg_name in check_hermes_rc2.PACKAGES:
        target = tmp_path / "wrong-target" if (broken_symlink and pkg_name == "quant_core") else (sp / pkg_name)
        (plugin_dir / "quant_lib" / pkg_name).symlink_to(target, target_is_directory=True)

    proc_root = tmp_path / "proc"
    proc_root.mkdir(parents=True)
    if include_proc_stat:
        pid_dir = proc_root / "4242"
        pid_dir.mkdir(parents=True)
        (proc_root / "stat").write_text(f"cpu 0 0 0\nbtime {btime}\n", encoding="utf-8")
        fields = ["S", "1", "4242", "4242"] + ["0"] * 15 + [str(proc_started_ticks)]
        (pid_dir / "stat").write_text(f"4242 (python3.14) {' '.join(fields)}\n", encoding="utf-8")
    return venv_dir, plugin_dir, proc_root


def test_hermes_rc2_detects_stale_pre_rc2_risk(tmp_path: Path):
    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(
        tmp_path, pkg_mtime=2_000_000_000, btime=1_999_999_000, proc_started_ticks=50_000, pyc_stale=True
    )
    runner = lambda _cmd: subprocess.CompletedProcess(
        [], 0, stdout="MainPID=4242\nActiveState=active\nSubState=running\nExecMainStartTimestamp=old\n", stderr=""
    )
    res = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner, proc_root=proc_root
    )
    assert res["status"] == "STALE_PRE_RC2_RISK"
    assert res["rc2_runtime_confirmed"] is False
    assert res["restart_required"] is True
    assert any("plugin_metadata_lagging" in a for a in res["advisories"])

    # Stale PYC alone (even if process started after pkg_mtime) also triggers STALE_PRE_RC2_RISK.
    venv_dir2, plugin_dir2, proc_root2 = _setup_hermes_fixture(
        tmp_path / "pyc_only", pkg_mtime=2_000_000_000, btime=2_000_000_000, proc_started_ticks=50_000, pyc_stale=True
    )
    res2 = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir2, plugin_dir=plugin_dir2, runner=runner, proc_root=proc_root2
    )
    assert res2["status"] == "STALE_PRE_RC2_RISK"
    assert res2["restart_required"] is True
    assert res2["rc2_runtime_confirmed"] is False


def test_hermes_rc2_post_restart_heuristics_yield_runtime_unverified(tmp_path: Path):
    # Healthy on-disk RC2 + active process started AFTER upgrade + clean PYC, WITHOUT in-process probe.
    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(
        tmp_path, pkg_mtime=2_000_000_000, btime=2_000_000_000, proc_started_ticks=50_000, pyc_stale=False
    )
    runner = lambda _cmd: subprocess.CompletedProcess(
        [], 0, stdout="MainPID=4242\nActiveState=active\nSubState=running\nExecMainStartTimestamp=new\n", stderr=""
    )
    with patch.object(check_hermes_rc2, "_default_runner", runner):
        rc = check_hermes_rc2.main(["--venv", str(venv_dir), "--plugin-dir", str(plugin_dir)])
    # Also verify directly with proc_root override:
    res = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner, proc_root=proc_root
    )
    assert rc == 2
    assert res["status"] == "RUNTIME_UNVERIFIED"
    assert res["rc2_runtime_confirmed"] is False
    assert res["restart_required"] is False
    assert "do not prove in-process Python imports" in res["reason"]


def test_hermes_rc2_missing_timestamps_yields_runtime_unverified_never_confirmed(tmp_path: Path, monkeypatch):
    runner = lambda _cmd: subprocess.CompletedProcess(
        [], 0, stdout="MainPID=4242\nActiveState=active\nSubState=running\n", stderr=""
    )
    # Case 1: missing /proc/<pid>/stat
    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(tmp_path / "noproc", include_proc_stat=False)
    res_noproc = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner, proc_root=proc_root
    )
    assert res_noproc["status"] == "RUNTIME_UNVERIFIED"
    assert res_noproc["rc2_runtime_confirmed"] is False
    assert res_noproc["restart_required"] is False

    # Case 2: missing venv_updated_epoch
    venv_dir2, plugin_dir2, proc_root2 = _setup_hermes_fixture(tmp_path / "nomtime")
    monkeypatch.setattr(
        check_hermes_rc2,
        "_read_dist_versions",
        lambda _sp: ({d: "1.0.0rc2" for d in check_hermes_rc2.DISTS}, None),
    )
    res_nomtime = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir2, plugin_dir=plugin_dir2, runner=runner, proc_root=proc_root2
    )
    assert res_nomtime["status"] == "RUNTIME_UNVERIFIED"
    assert res_nomtime["rc2_runtime_confirmed"] is False
    assert res_nomtime["restart_required"] is False


def test_hermes_rc2_detects_non_rc2_symlink_mismatch_and_inactive(tmp_path: Path):
    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(tmp_path / "c1", dist_version="0.8.0")
    runner = lambda _cmd: subprocess.CompletedProcess(
        [], 0, stdout="MainPID=4242\nActiveState=active\nSubState=running\n", stderr=""
    )
    r_ver = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner, proc_root=proc_root
    )
    assert r_ver["status"] == "NON_RC2_ON_DISK"
    assert r_ver["rc2_runtime_confirmed"] is False

    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(tmp_path / "c2", broken_symlink=True)
    r_sym = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner, proc_root=proc_root
    )
    assert r_sym["status"] == "SYMLINK_MISMATCH"
    assert r_sym["rc2_runtime_confirmed"] is False

    venv_dir, plugin_dir, proc_root = _setup_hermes_fixture(tmp_path / "c3")
    runner_inactive = lambda _cmd: subprocess.CompletedProcess(
        [], 0, stdout="MainPID=0\nActiveState=inactive\nSubState=dead\n", stderr=""
    )
    r_inact = check_hermes_rc2.inspect_hermes_rc2(
        venv_dir=venv_dir, plugin_dir=plugin_dir, runner=runner_inactive, proc_root=proc_root
    )
    assert r_inact["status"] == "SERVICE_INACTIVE"
    assert r_inact["rc2_runtime_confirmed"] is False


# ---------------------------------------------------------------------------
# S6-F08: Strict Calendar-Only Timer Contract, Drop-In Rejection, & Loaded State
# ---------------------------------------------------------------------------


def _systemctl_timer_output(
    *,
    fragment_path: Path | str,
    on_calendar: str | list[str] | None = run_radar.CADENCE_ONCALENDAR["4h"],
    next_elapse: str = "(null)",
    load_state: str = "loaded",
    drop_in_paths: str = "",
    need_daemon_reload: str = "no",
    timers_monotonic: str | list[str] | None = None,
    unit: str = "quant-s6-radar.service",
) -> str:
    lines = [
        f"Unit={unit}",
        f"LoadState={load_state}",
        f"FragmentPath={fragment_path}",
        f"DropInPaths={drop_in_paths}",
        f"NeedDaemonReload={need_daemon_reload}",
    ]
    if isinstance(on_calendar, str):
        lines.append(f"TimersCalendar={{ OnCalendar={on_calendar} ; next_elapse={next_elapse} }}")
    elif isinstance(on_calendar, list):
        for entry in on_calendar:
            lines.append(f"TimersCalendar={entry}")
    if isinstance(timers_monotonic, str):
        lines.append(f"TimersMonotonic={timers_monotonic}")
    elif isinstance(timers_monotonic, list):
        for entry in timers_monotonic:
            lines.append(f"TimersMonotonic={entry}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    ("label", "extra_timer_body"),
    [
        ("on_active_sec", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnActiveSec=10m\n"),
        ("on_boot_sec", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnBootSec=5m\n"),
        ("on_startup_sec", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnStartupSec=1m\n"),
        ("on_unit_active_sec", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnUnitActiveSec=1h\n"),
        ("on_unit_inactive_sec", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnUnitInactiveSec=1h\n"),
        ("on_clock_change", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnClockChange=yes\n"),
        ("on_timezone_change", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnTimezoneChange=yes\n"),
        ("other_on_directive", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnSuccess=evil.service\n"),
        ("duplicate_on_calendar", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnCalendar=*-*-* *:05:00 UTC\n"),
        ("reset_and_override_on_calendar", "OnCalendar=*-*-* 00/4:05:00 UTC\nOnCalendar=\nOnCalendar=*-*-* *:05:00 UTC\n"),
        ("lowercase_oncalendar", "oncalendar=*-*-* 00/4:05:00 UTC\n"),
        ("wrong_target_unit", "OnCalendar=*-*-* 00/4:05:00 UTC\nUnit=other-radar.service\n"),
        ("line_continuation", "OnCalendar=*-*-* 00/4:05:00 UTC \\\nOnUnitActiveSec=1h\n"),
    ],
)
def test_s6_f08_forbidden_timer_directives_fail_closed(radar_env, label, extra_timer_body):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    bad_timer = radar_env["tmp_path"] / f"{label}.timer"
    bad_timer.write_text(
        "[Unit]\nDescription=Bad Timer\n\n[Timer]\n" + extra_timer_body,
        encoding="utf-8",
    )
    bad_timer.chmod(0o644)

    with pytest.raises(run_radar.ApprovalError):
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=bad_timer,
            verify_systemd_timer=True,
            now=NOW,
        )
    radar_env["execute"].assert_not_called()

    venv_dir = _make_fake_venv(radar_env["tmp_path"] / f"venv-{label}")
    runner, _ = _mock_preflight_runner()
    for req_app, ver_timer in ((False, None), (True, True)):
        report = preflight_radar.run_preflight(
            state_dir=radar_env["state_dir"],
            venv_dir=venv_dir,
            approval_path=radar_env["approval_path"],
            require_approval=req_app,
            expected_cadence="4h",
            timer_unit_path=bad_timer,
            verify_systemd_timer=ver_timer,
            now=NOW,
            expected_uid=os.geteuid(),
            boot="b1",
            wall_ms=int(NOW.timestamp() * 1000),
            mono_ms=10_000,
            runner=runner,
        )
        assert report["ok"] is False
        assert report["checks"]["owner_approval"]["state"] == "TIMER_UNIT_INVALID"


@pytest.mark.parametrize("with_conf_file", [True, False])
def test_s6_f08_adjacent_dropin_directory_fails_closed(radar_env, with_conf_file):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]
    dropin_dir = timer_path.parent / f"{timer_path.name}.d"
    dropin_dir.mkdir(mode=0o755)
    if with_conf_file:
        (dropin_dir / "override.conf").write_text(
            "[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:05:00 UTC\n",
            encoding="utf-8",
        )

    with pytest.raises(run_radar.ApprovalError, match="drop-in"):
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=timer_path,
            verify_systemd_timer=True,
            now=NOW,
        )
    radar_env["execute"].assert_not_called()

    venv_dir = _make_fake_venv(radar_env["tmp_path"] / f"venv-dropin-{with_conf_file}")
    runner, _ = _mock_preflight_runner()
    for req_app, ver_timer in ((False, None), (True, True)):
        report = preflight_radar.run_preflight(
            state_dir=radar_env["state_dir"],
            venv_dir=venv_dir,
            approval_path=radar_env["approval_path"],
            require_approval=req_app,
            expected_cadence="4h",
            timer_unit_path=timer_path,
            verify_systemd_timer=ver_timer,
            now=NOW,
            expected_uid=os.geteuid(),
            boot="b1",
            wall_ms=int(NOW.timestamp() * 1000),
            mono_ms=10_000,
            runner=runner,
        )
        assert report["ok"] is False
        assert report["checks"]["owner_approval"]["state"] == "TIMER_UNIT_INVALID"


@pytest.mark.parametrize(
    ("cadence", "timers_monotonic", "next_elapse"),
    [
        ("4h", None, "(null)"),
        ("1h", "", "Thu 2026-11-26 16:05:00 UTC"),
    ],
)
def test_s6_f08_loaded_systemd_timer_validates_clean_4h_and_1h(radar_env, cadence, timers_monotonic, next_elapse):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": cadence})
    timer_path = write_timer_unit(
        radar_env["tmp_path"] / f"quant-s6-radar-{cadence}.timer",
        run_radar.CADENCE_ONCALENDAR[cadence],
    )
    systemctl_cmds: list[list[str]] = []

    def systemd_ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        systemctl_cmds.append(cmd)
        out = _systemctl_timer_output(
            fragment_path=timer_path,
            on_calendar=run_radar.CADENCE_ONCALENDAR[cadence],
            next_elapse=next_elapse,
            timers_monotonic=timers_monotonic,
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    radar_env["execute"].side_effect = [
        reply(SCAN),
        *(reply({"card_id": cid, "status": "SENT"}) for cid in CARD_IDS),
    ]
    summary = run_radar.run(
        expected_cadence=cadence,
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        systemd_runner=systemd_ok,
        now=NOW,
    )
    assert summary["cadence"] == cadence
    assert summary["delivered"] == CARD_IDS
    expected_show_cmd = [
        "systemctl",
        "show",
        timer_path.name,
        "--property=" + ",".join(run_radar.SYSTEMD_TIMER_PROPERTIES),
    ]
    assert systemctl_cmds == [expected_show_cmd] * 4

    venv_dir = _make_fake_venv(radar_env["tmp_path"] / f"venv-ok-{cadence}")
    base_runner, pre_calls = _mock_preflight_runner()

    def combined_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "systemctl":
            return systemd_ok(cmd)
        return base_runner(cmd)

    report = preflight_radar.run_preflight(
        state_dir=radar_env["state_dir"],
        venv_dir=venv_dir,
        approval_path=radar_env["approval_path"],
        require_approval=True,
        expected_cadence=cadence,
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=combined_runner,
    )
    assert report["ok"] is True
    assert report["execution_mode"] == "RECURRING_TIMER"
    assert report["systemd_timer_verified"] is True
    assert report["checks"]["owner_approval"]["execution_mode"] == "RECURRING_TIMER"
    assert report["checks"]["owner_approval"]["systemd_timer_verified"] is True
    assert len(pre_calls) == 4


@pytest.mark.parametrize(
    ("case_name", "show_kwargs"),
    [
        ("need_daemon_reload", {"need_daemon_reload": "yes"}),
        ("drop_in_paths", {"drop_in_paths": "/etc/systemd/system/quant-s6-radar.timer.d/override.conf"}),
        ("monotonic_trigger", {"timers_monotonic": "{ OnUnitActiveUSec=1h ; next_elapse=59min }"}),
        ("calendar_mismatch_1h", {"on_calendar": run_radar.CADENCE_ONCALENDAR["1h"]}),
        (
            "multiple_calendars",
            {
                "on_calendar": [
                    "{ OnCalendar=*-*-* 00/4:05:00 UTC ; next_elapse=(null) }",
                    "{ OnCalendar=*-*-* *:05:00 UTC ; next_elapse=(null) }",
                ]
            },
        ),
        ("missing_timers_calendar", {"on_calendar": None}),
        ("unparseable_timers_calendar", {"on_calendar": ["invalid-calendar-blob"]}),
        ("fragment_path_mismatch", {"fragment_path": "/tmp/evil/quant-s6-radar.timer"}),
        ("unit_mismatch", {"unit": "evil-radar.service"}),
        ("load_state_not_found", {"load_state": "not-found"}),
        ("load_state_masked", {"load_state": "masked"}),
    ],
)
def test_s6_f08_loaded_systemd_timer_drift_counterexamples_fail_closed(radar_env, case_name, show_kwargs):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]
    merged = {"fragment_path": timer_path, **show_kwargs}

    def drift_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=_systemctl_timer_output(**merged), stderr="")

    with pytest.raises(run_radar.ApprovalError):
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=timer_path,
            verify_systemd_timer=True,
            systemd_runner=drift_runner,
            now=NOW,
        )
    radar_env["execute"].assert_not_called()

    venv_dir = _make_fake_venv(radar_env["tmp_path"] / f"venv-drift-{case_name}")
    base_runner, _ = _mock_preflight_runner()

    def combined_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "systemctl":
            return drift_runner(cmd)
        return base_runner(cmd)

    report = preflight_radar.run_preflight(
        state_dir=radar_env["state_dir"],
        venv_dir=venv_dir,
        approval_path=radar_env["approval_path"],
        require_approval=True,
        expected_cadence="4h",
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=combined_runner,
    )
    assert report["ok"] is False
    assert report["systemd_timer_verified"] is False
    assert report["checks"]["owner_approval"]["state"] == "SYSTEMD_TIMER_INVALID"


def test_s6_f08_systemctl_error_and_interstage_reload_drift_fail_closed(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]

    def failing_systemctl(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to connect to bus")

    with pytest.raises(run_radar.ApprovalError, match="systemctl show"):
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=timer_path,
            verify_systemd_timer=True,
            systemd_runner=failing_systemctl,
            now=NOW,
        )
    radar_env["execute"].assert_not_called()

    # Inter-stage NeedDaemonReload=yes drift halts before card 0 delivery.
    show_calls = 0

    def drift_mid_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal show_calls
        show_calls += 1
        reload_state = "no" if show_calls == 1 else "yes"
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=_systemctl_timer_output(fragment_path=timer_path, need_daemon_reload=reload_state),
            stderr="",
        )

    radar_env["execute"].return_value = reply(SCAN)
    with pytest.raises(run_radar.PartialDeliveryError, match="NeedDaemonReload") as exc_info:
        run_radar.run(
            expected_cadence="4h",
            timer_unit_path=timer_path,
            verify_systemd_timer=True,
            systemd_runner=drift_mid_run,
            now=NOW,
        )
    assert exc_info.value.delivered_card_ids == ()
    assert exc_info.value.failed_card_id == CARD_IDS[0]
    assert radar_env["execute"].call_count == 1


def test_s6_f08_operational_modes_cli_and_installed_path_auto_verify(radar_env, capsys):
    assert run_radar.is_installed_systemd_timer_path(Path("/etc/systemd/system/quant-s6-radar.timer")) is True
    assert run_radar.should_verify_systemd_timer(Path("/etc/systemd/system/quant-s6-radar.timer"), None) is True
    assert run_radar.is_installed_systemd_timer_path(radar_env["timer_path"]) is False
    assert run_radar.should_verify_systemd_timer(radar_env["timer_path"], None) is False
    assert run_radar.should_verify_systemd_timer(radar_env["timer_path"], True) is True

    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]

    # CLI requires either --timer-unit or --manual-field-run.
    with pytest.raises(SystemExit) as exc_missing_mode:
        run_radar.main(["--expected-cadence", "4h"])
    assert exc_missing_mode.value.code != 0

    # Mutually exclusive combinations must fail closed.
    with pytest.raises(SystemExit) as exc_conflict:
        run_radar.main(["--expected-cadence", "4h", "--manual-field-run", "--timer-unit", str(timer_path)])
    assert exc_conflict.value.code != 0

    with pytest.raises(SystemExit) as exc_manual_verify:
        run_radar.main(["--expected-cadence", "4h", "--manual-field-run", "--verify-systemd-timer"])
    assert exc_manual_verify.value.code != 0

    with pytest.raises(SystemExit) as exc_pre_missing_timer:
        preflight_radar.main(["--verify-systemd-timer"])
    assert exc_pre_missing_timer.value.code != 0

    with pytest.raises(SystemExit) as exc_pre_conflict:
        preflight_radar.main(["--manual-field-run", "--verify-systemd-timer"])
    assert exc_pre_conflict.value.code != 0

    # Manual bounded field run CLI invokes run(..., manual_field_run=True, verify_systemd_timer=False) cleanly without timer unit.
    with patch.object(run_radar, "run", return_value={"delivered": CARD_IDS}) as mocked_run:
        rc_manual_cli = run_radar.main(["--expected-cadence", "4h", "--manual-field-run"])
    assert rc_manual_cli == 0
    mocked_run.assert_called_once_with(
        expected_cadence="4h",
        timer_unit_path=None,
        manual_field_run=True,
        verify_systemd_timer=False,
    )

    radar_env["execute"].side_effect = [
        reply(SCAN),
        *(reply({"card_id": cid, "status": "SENT"}) for cid in CARD_IDS),
    ]
    summary_manual = run_radar.run(expected_cadence="4h", manual_field_run=True, now=NOW)
    assert summary_manual["delivered"] == CARD_IDS
    capsys.readouterr()

    # Offline rendered timer check via CLI exits 0 without touching systemctl (Stage 4A only).
    venv_dir = _make_fake_venv(radar_env["tmp_path"] / "venv-cli")
    base_runner, _ = _mock_preflight_runner()
    with patch.object(preflight_radar, "_default_runner", base_runner):
        rc_offline_4a = preflight_radar.main([
            "--state", str(radar_env["state_dir"]),
            "--venv", str(venv_dir),
            "--approval", str(radar_env["tmp_path"] / "absent-approval"),
            "--timer-unit", str(timer_path),
            "--expected-cadence", "4h",
        ])
        assert rc_offline_4a == 0
        offline_4a = json.loads(capsys.readouterr().out)
        assert offline_4a["execution_mode"] == "OFFLINE_TIMER_FILE"
        assert offline_4a["systemd_timer_verified"] is False
        assert offline_4a["checks"]["owner_approval"]["state"] == "ABSENT_STAGE4A_INACTIVE"

        real_now = datetime.now(timezone.utc)
        write_approval(
            radar_env["approval_path"],
            radar_env["config_sha256"],
            overrides={
                "cadence": "4h",
                "valid_from_utc": (real_now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "valid_until_utc": (real_now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        rc_manual_4b = preflight_radar.main([
            "--state", str(radar_env["state_dir"]),
            "--venv", str(venv_dir),
            "--approval", str(radar_env["approval_path"]),
            "--require-approval",
            "--expected-cadence", "4h",
            "--manual-field-run",
        ])
    assert rc_manual_4b == 0
    manual_4b = json.loads(capsys.readouterr().out)
    assert manual_4b["execution_mode"] == "MANUAL_FIELD_RUN"
    assert manual_4b["systemd_timer_verified"] is False
    assert manual_4b["checks"]["owner_approval"]["state"] == "ACTIVE_APPROVED"


def test_s6_f08_r3_direct_api_no_mode_fails_closed(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})

    with pytest.raises(run_radar.ApprovalError, match="DIRECT_API_NO_MODE"):
        run_radar.run(expected_cadence="4h", now=NOW)

    with pytest.raises(run_radar.ApprovalError, match="DIRECT_API_NO_MODE"):
        run_radar.run(now=NOW)

    with pytest.raises(run_radar.ApprovalError, match="DIRECT_API_NO_MODE"):
        run_radar.run(expected_cadence="4h", manual_field_run=False, verify_systemd_timer=False, now=NOW)

    with pytest.raises(run_radar.ApprovalError, match="cannot be combined"):
        run_radar.run(
            expected_cadence="4h",
            manual_field_run=True,
            timer_unit_path=radar_env["timer_path"],
            now=NOW,
        )

    with pytest.raises(run_radar.ApprovalError, match="cannot be combined"):
        run_radar.run(
            expected_cadence="4h",
            manual_field_run=True,
            verify_systemd_timer=True,
            now=NOW,
        )

    with pytest.raises(run_radar.ApprovalError, match="requires --timer-unit"):
        run_radar.run(expected_cadence="4h", verify_systemd_timer=True, now=NOW)

    radar_env["execute"].assert_not_called()


def test_s6_f08_r3_offline_timer_live_path_fails_closed(radar_env):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]
    installed_timer = Path("/etc/systemd/system/quant-s6-radar.timer")

    with pytest.raises(run_radar.ApprovalError, match="OFFLINE_TIMER_LIVE_PATH"):
        run_radar.run(expected_cadence="4h", timer_unit_path=timer_path, now=NOW)

    with pytest.raises(run_radar.ApprovalError, match="OFFLINE_TIMER_LIVE_PATH"):
        run_radar.run(expected_cadence="4h", timer_unit_path=timer_path, verify_systemd_timer=False, now=NOW)

    with pytest.raises(run_radar.ApprovalError, match="OFFLINE_TIMER_LIVE_PATH"):
        run_radar.run(expected_cadence="4h", timer_unit_path=installed_timer, now=NOW)

    with pytest.raises(SystemExit) as exc_cli_tmp:
        run_radar.main(["--expected-cadence", "4h", "--timer-unit", str(timer_path)])
    assert exc_cli_tmp.value.code != 0

    with pytest.raises(SystemExit) as exc_cli_installed:
        run_radar.main(["--expected-cadence", "4h", "--timer-unit", str(installed_timer)])
    assert exc_cli_installed.value.code != 0

    radar_env["execute"].assert_not_called()

    with patch.object(run_radar, "run", return_value={"delivered": CARD_IDS}) as mocked_run:
        rc_ok = run_radar.main([
            "--expected-cadence", "4h",
            "--timer-unit", str(timer_path),
            "--verify-systemd-timer",
        ])
    assert rc_ok == 0
    mocked_run.assert_called_once_with(
        expected_cadence="4h",
        timer_unit_path=timer_path,
        manual_field_run=False,
        verify_systemd_timer=True,
    )


def test_s6_f08_r3_preflight_require_approval_rejects_offline_timer_only(radar_env, capsys):
    write_approval(radar_env["approval_path"], radar_env["config_sha256"], overrides={"cadence": "4h"})
    timer_path = radar_env["timer_path"]
    venv_dir = _make_fake_venv(radar_env["tmp_path"] / "venv-r3-preflight")
    base_runner, _ = _mock_preflight_runner()

    # Activation-readiness preflight (--require-approval) rejects offline-only timer checks.
    report_blocked = preflight_radar.run_preflight(
        state_dir=radar_env["state_dir"],
        venv_dir=venv_dir,
        approval_path=radar_env["approval_path"],
        require_approval=True,
        expected_cadence="4h",
        timer_unit_path=timer_path,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=base_runner,
    )
    assert report_blocked["ok"] is False
    assert report_blocked["systemd_timer_verified"] is False
    assert report_blocked["execution_mode"] == "OFFLINE_TIMER_FILE"
    assert report_blocked["checks"]["owner_approval"]["state"] == "SYSTEMD_TIMER_VERIFICATION_REQUIRED"

    with patch.object(preflight_radar, "_default_runner", base_runner):
        rc_cli_blocked = preflight_radar.main([
            "--state", str(radar_env["state_dir"]),
            "--venv", str(venv_dir),
            "--approval", str(radar_env["approval_path"]),
            "--require-approval",
            "--expected-cadence", "4h",
            "--timer-unit", str(timer_path),
        ])
    assert rc_cli_blocked == 2
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["ok"] is False
    assert cli_report["checks"]["owner_approval"]["state"] == "SYSTEMD_TIMER_VERIFICATION_REQUIRED"

    # Offline preflight WITHOUT --require-approval remains cleanly supported.
    report_offline = preflight_radar.run_preflight(
        state_dir=radar_env["state_dir"],
        venv_dir=venv_dir,
        approval_path=radar_env["tmp_path"] / "absent",
        require_approval=False,
        expected_cadence="4h",
        timer_unit_path=timer_path,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=base_runner,
    )
    assert report_offline["ok"] is True
    assert report_offline["execution_mode"] == "OFFLINE_TIMER_FILE"
    assert report_offline["systemd_timer_verified"] is False

    # Passing verify_systemd_timer=True with clean loaded systemd timer state succeeds cleanly.
    def ok_combined(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "systemctl":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_systemctl_timer_output(fragment_path=timer_path), stderr=""
            )
        return base_runner(cmd)

    report_ready = preflight_radar.run_preflight(
        state_dir=radar_env["state_dir"],
        venv_dir=venv_dir,
        approval_path=radar_env["approval_path"],
        require_approval=True,
        expected_cadence="4h",
        timer_unit_path=timer_path,
        verify_systemd_timer=True,
        now=NOW,
        expected_uid=os.geteuid(),
        boot="b1",
        wall_ms=int(NOW.timestamp() * 1000),
        mono_ms=10_000,
        runner=ok_combined,
    )
    assert report_ready["ok"] is True
    assert report_ready["execution_mode"] == "RECURRING_TIMER"
    assert report_ready["systemd_timer_verified"] is True


# ---------------------------------------------------------------------------
# S6-F03, S6-F05, S6-F06, S6-F07, S6-F08: Templates, Example JSON, Runbook, & -I -B
# ---------------------------------------------------------------------------


def test_systemd_templates_and_example_approval_hardening():
    radar_dir = Path(__file__).resolve().parent
    service = (radar_dir / "quant-s6-radar.service.in").read_text(encoding="utf-8")
    timer = (radar_dir / "quant-s6-radar.timer.in").read_text(encoding="utf-8")
    example = json.loads((radar_dir / "owner-approved.example.json").read_text(encoding="utf-8"))

    for required in (
        "ConditionPathExists=/etc/quant-s6-radar/owner-recurrence-v2.json",
        "ExecStart=/root/.quant-v080-venv/bin/python -I -B /etc/quant-s6-radar/run_radar.py "
        "--expected-cadence 15m-5m --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer",
        "Restart=no",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ReadOnlyPaths=/etc/quant-s6-radar /root/.quant-v080-venv",
        "ReadWritePaths=/root/.quant-v080",
        "InaccessiblePaths=/root/.hermes /root/workspace",
        "CapabilityBoundingSet=",
    ):
        assert required in service
    assert "ProtectHome=yes" not in service

    assert "ConditionPathExists=/etc/quant-s6-radar/owner-recurrence-v2.json" in timer
    assert "OnCalendar=*-*-* *:00/5:15 UTC" in timer
    assert "Persistent=false" in timer
    assert "RandomizedDelaySec=0" in timer

    assert run_radar.REQUIRED_APPROVAL_KEYS <= example.keys()
    assert example["cadence"] in run_radar.ALLOWED_CADENCES
    assert example["revoked"] is True


def test_runbook_documents_required_s6_f01_to_f08_sections():
    runbook = (Path(__file__).resolve().parents[2] / "docs/s6-radar-runbook.md").read_text(encoding="utf-8")
    for marker in (
        "S6-F01",
        "S6-F02",
        "S6-F03",
        "S6-F04",
        "S6-F05",
        "S6-F06",
        "S6-F07",
        "S6-F08",
        "@CADENCE_KEY@",
        "@CADENCE_ONCALENDAR@",
        "FEISHU_DESTINATION_MISMATCH",
        "--expected-receive-id",
        "--verify-systemd-timer",
        "--manual-field-run",
        "DIRECT_API_NO_MODE",
        "OFFLINE_TIMER_LIVE_PATH",
        "SYSTEMD_TIMER_VERIFICATION_REQUIRED",
        "NeedDaemonReload",
        "DropInPaths",
        "TimersMonotonic",
        "STALE_PRE_RC2_RISK",
        "RUNTIME_UNVERIFIED",
        "RC2_RUNTIME_CONFIRMED",
        "NOT an atomic filesystem exchange",
        "Mid-swap interruption recovery",
        "Owner-approved gateway restart window",
        "Bounded first field run checklist",
    ):
        assert marker in runbook


@pytest.mark.parametrize("script_name", ["run_radar.py", "preflight_radar.py", "check_hermes_rc2.py"])
def test_scripts_support_python_isolated_mode(script_name: str):
    script = Path(__file__).resolve().parent / script_name
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(script), "--help"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert script_name in proc.stdout


def test_manual_v2_field_flag_refuses_legacy_or_timer_arguments(monkeypatch):
    def unexpected():
        pytest.fail("ambiguous manual V2 Field invocation")

    monkeypatch.setattr(run_radar, "run_field", unexpected)
    for extra in (["--expected-cadence", "15m-5m"], ["--verify-systemd-timer"],
                  ["--timer-unit", "quant-s6-radar.timer"], ["--manual-field-run"]):
        with pytest.raises(SystemExit) as caught:
            run_radar.main(["--manual-v2-field", *extra])
        assert caught.value.code == 2


@pytest.mark.parametrize(("delivery", "expected_exit"), [
    ({"multi_horizon_advisory_error": "FAILED"}, 1),
    ({"multi_horizon_delivery": [{"status": "FAILED"}]}, 1),
    ({"unified_opportunity_delivery": [{"status": "NOT_SENT"}]}, 1),
    ({"market_summary_delivery": {"status": "UNKNOWN_DELIVERY"}}, 1),
    ({"market_summary_error": "SUMMARY_MIXED_PUBLICATION"}, 1),
    ({
        "multi_horizon_delivery": [{"status": "SENT"}],
        "unified_opportunity_delivery": [{"status": "ALREADY_SENT"}, {"status": "SKIPPED"}],
        "market_summary_delivery": {"status": "SKIPPED_NO_VALID_PUBLICATION"},
    }, 0),
    ({"market_summary_delivery": {"status": "ALREADY_SENT"}}, 0),
])
def test_manual_v2_field_reports_combined_delivery_status(monkeypatch, delivery, expected_exit):
    monkeypatch.setattr(run_radar, "run_field", lambda: {"scan": "PUBLISHED"} | delivery)
    assert run_radar.main(["--manual-v2-field"]) == expected_exit
