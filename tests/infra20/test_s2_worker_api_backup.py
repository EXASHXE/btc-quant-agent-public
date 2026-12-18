"""End-to-end INFRA-2 tests: ExecutionWorker, /v1/commands, execution_lift, UTC daily-loss restart, S1-04/S1-08, lean auth & backup rehearsal."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from decimal import Decimal

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_store import EXECUTION_APP_ID, ExecutionReader
from quant_api.execution_worker import ExecutionWorker, PersistenceQuarantineError
from quant_api.push.notifier import Severity
from quant_api.push.ntfy import NtfyPushAdapter
from scripts.ops.rehearse_infra20_backup import run_offline_rehearsal

from quant_core.execution_kernel import AccountState
from quant_transport.trade_fixture import FixtureExchange

NOW = 1_765_000_000_000
TOPICS = {
    Severity.CRITICAL: "sim-crit",
    Severity.OPPORTUNITY: "sim-opp",
    Severity.INFO: "sim-info",
}


def _mock_ntfy_adapter(sent: list[dict], *, base_url: str = "http://127.0.0.1:2586") -> NtfyPushAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(
            200, json={"event": "message", "topic": body["topic"], "id": f"ack-{len(sent)}"}
        )

    return NtfyPushAdapter(base_url, TOPICS, "local-ntfy-token", transport=httpx.MockTransport(handler))


def test_release_default_disabled_and_live_mode_blocked(tmp_path):
    # Release default stays TRADE_MODE=DISABLED
    cfg = Config(tmp_path)
    assert cfg.trade_mode == "DISABLED"
    assert cfg.auth_mode == "LOCAL_LOOPBACK"

    # LIVE_OWNER_CONFIRMED is hard-blocked in Config
    with pytest.raises(ValueError, match="INVALID_TRADE_MODE"):
        Config(tmp_path, trade_mode="LIVE_OWNER_CONFIRMED")

    # Relaxed build_pin accepts short git SHA / label; loopback HTTP ntfy allowed
    cfg_ok = Config(
        tmp_path,
        build_pin="ee0b594-infra2",
        ntfy_base_url="http://127.0.0.1:2586",
        ntfy_topics=(("CRITICAL", "c"), ("OPPORTUNITY", "o"), ("INFO", "i")),
    )
    assert cfg_ok.build_pin == "ee0b594-infra2"

    # POST /v1/commands fails closed (403) when TRADE_MODE=DISABLED
    app = create_app(cfg, now=lambda: NOW)
    client = TestClient(app)
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    health = client.get("/v1/health").json()
    assert health["trade_mode"] == "DISABLED" and health["auth_mode"] == "LOCAL_LOOPBACK"

    res = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "disabled-1",
            "command_type": "ARM_KILL_SWITCH",
            "confirm": True,
        },
    )
    assert res.status_code == 403 and res.json()["reason"] == "TRADE_MODE_DISABLED"


def test_simulation_commands_lifecycle_execution_lift_s1_08_and_s1_04(tmp_path):
    clock = [NOW]
    sent: list[dict] = []
    cfg = Config(
        tmp_path,
        trade_mode="SIMULATION",
        build_pin="s2-sim",
        ntfy_base_url="http://127.0.0.1:2586",
        ntfy_topics=(("CRITICAL", "sim-crit"), ("OPPORTUNITY", "sim-opp"), ("INFO", "sim-info")),
    )
    adapter = _mock_ntfy_adapter(sent)
    worker = ExecutionWorker(cfg, now=lambda: clock[0], initial_cash=Decimal("10000"))
    app = create_app(cfg, now=lambda: clock[0], push_adapter=adapter, execution_worker=worker)
    client = TestClient(app)

    # Verify trade_execution.sqlite uses DELETE journal mode and correct application_id
    with sqlite3.connect(cfg.execution_db) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert db.execute("PRAGMA application_id").fetchone()[0] == EXECUTION_APP_ID

    # 1) High-impact command without confirm=True rejected with 422
    no_confirm = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-no-confirm",
            "command_type": "CONFIRM",
            "confirm": False,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "entry_price": "65000",
            "stop_price": "63000",
        },
    )
    assert no_confirm.status_code == 422 and no_confirm.json()["reason"] == "EXPLICIT_CONFIRMATION_REQUIRED"

    # 2) SHADOW_ONLY strategy hard-blocked from Layer 3 even in SIMULATION
    shadow_block = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-shadow-block",
            "command_type": "CONFIRM",
            "confirm": True,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "entry_price": "65000",
            "stop_price": "63000",
            "observation_mode": "SHADOW_OBSERVATION",
            "governance_ceiling": "SHADOW_ONLY",
        },
    )
    assert shadow_block.status_code == 422
    assert "SHADOW_ONLY_BLOCKED_FROM_LAYER3" in shadow_block.json()["result"]["rejection_reasons"]

    # 3) CONFIRM valid SIMULATION order -> fills -> attaches SL protection -> records ExecutionLift -> emits S1-08 INFO FILL push
    confirm_body = {
        "idempotency_key": "cmd-confirm-1",
        "command_type": "CONFIRM",
        "confirm": True,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "order_type": "POST_ONLY_TTL",
        "entry_price": "65000",
        "stop_price": "63000",
        "current_price": "65000",
        "leverage": "3",
        "margin_mode": "ISOLATED",
        "strategy_id": "B2_TREND_SETUP_V1",
        "requested_risk_fraction": "0.005",
        "episode_id": "ep-sim-lift-1",
        "simulate_fill": True,
    }
    c1 = client.post("/v1/commands", json=confirm_body)
    assert c1.status_code == 200
    body1 = c1.json()
    assert body1["command_status"] == "PROCESSED"
    assert body1["result"]["status"] == "FILLED"
    assert body1["result"]["protection_client_order_id"] is not None
    assert body1["result"]["execution_lift"]["double_count_guard_passed"] is True
    assert any("FILL" in msg["message"] for msg in sent)

    # Idempotent replay returns identical result; conflicting payload with same key returns 409
    replay = client.post("/v1/commands", json=confirm_body)
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    conflict = client.post("/v1/commands", json={**confirm_body, "entry_price": "65100"})
    assert conflict.status_code == 409 and conflict.json()["reason"] == "IDEMPOTENCY_CONFLICT"

    # 4) Live execution_lift wired into BOTH GET /v1/attribution and AI get_scorecard!
    attr = client.get("/v1/attribution").json()
    lift = attr["components"]["execution_lift"]
    assert lift["status"] == "AVAILABLE"
    assert lift["sample_count"] == 1
    assert lift["observed_minus_shadow_bps"] is not None
    assert lift["double_count_guard_passed"] is True
    sc_tool = app.state.toolbox.invoke("get_scorecard", {"symbol": "BTCUSDT"})
    assert sc_tool["execution_lift"]["status"] == "AVAILABLE"
    assert sc_tool["execution_lift"]["sample_count"] == 1

    # 5) Resting order -> TWEAK -> CANCEL + SNOOZE + TRIGGER_RECONCILE
    clock[0] += 1_000
    resting = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-rest-1",
            "command_type": "CONFIRM",
            "confirm": True,
            "symbol": "ETHUSDT",
            "side": "BUY",
            "order_type": "LIMIT",
            "entry_price": "3200",
            "stop_price": "3100",
            "current_price": "3200",
            "leverage": "2",
            "margin_mode": "ISOLATED",
            "strategy_id": "B2_TREND_SETUP_V1",
            "requested_risk_fraction": "0.005",
            "simulate_fill": False,
        },
    )
    assert resting.status_code == 200
    rest_cid = resting.json()["result"]["client_order_id"]
    tweak = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-tweak-1",
            "command_type": "TWEAK",
            "client_order_id": rest_cid,
            "symbol": "ETHUSDT",
            "entry_price": "3190",
            "quantity": resting.json()["result"]["quantity"],
        },
    )
    assert tweak.status_code == 200 and tweak.json()["result"]["status"] == "AMENDED"
    cancel = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-cancel-1",
            "command_type": "CANCEL",
            "client_order_id": rest_cid,
            "symbol": "ETHUSDT",
        },
    )
    assert cancel.status_code == 200 and cancel.json()["result"]["status"] == "CANCELED"
    snooze = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-snooze-1",
            "command_type": "SNOOZE",
            "episode_id": "ep-snooze-1",
            "symbol": "BTCUSDT",
            "snooze_until_ms": clock[0] + 600_000,
        },
    )
    assert snooze.status_code == 200 and snooze.json()["result"]["status"] == "SNOOZED"

    # 6) ARM_KILL_SWITCH -> CRITICAL push emitted (S1-08) -> S1-04 direct HUMAN_ACTION -> DISARM_KILL_SWITCH
    clock[0] += 1_000
    arm = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-arm-ks",
            "command_type": "ARM_KILL_SWITCH",
            "confirm": True,
            "reason": "drill_halt",
        },
    )
    assert arm.status_code == 200 and arm.json()["result"]["kill_switch_armed"] is True
    assert any("KILL_SWITCH" in msg["message"] for msg in sent)
    risk_halted = client.get("/v1/risk").json()
    assert risk_halted["account_state"] == "HALTED" and risk_halted["kill_switch_armed"] is True

    # S1-04: Direct HUMAN_ACTION on CRITICAL push without fabricating DEVICE_RECEIPT
    unack = client.get("/v1/notifications?unacknowledged_critical=true").json()["notifications"]
    assert len(unack) >= 1
    ks_notif = next(n for n in unack if n["dedupe_key"].startswith("kill_switch_"))
    ack_res = client.post(
        "/v1/notifications/receipt",
        json={
            "dedupe_key": ks_notif["dedupe_key"],
            "revision": ks_notif["revision"],
            "state": "HUMAN_ACTION",
            "evidence_id": "ui-owner-direct-ack",
        },
    )
    assert ack_res.status_code == 200
    assert ack_res.json()["receipts"] == ["ATTEMPTED", "PROVIDER_ACK", "HUMAN_ACTION"]

    # FLATTEN_REDUCE_ONLY closes BTCUSDT position safely & DISARM_KILL_SWITCH restores READY
    clock[0] += 1_000
    flat = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-flatten-1",
            "command_type": "FLATTEN_REDUCE_ONLY",
            "confirm": True,
        },
    )
    assert flat.status_code == 200 and flat.json()["result"]["flattened_positions"] == 1
    disarm = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "cmd-disarm-ks",
            "command_type": "DISARM_KILL_SWITCH",
            "confirm": True,
        },
    )
    assert disarm.status_code == 200 and disarm.json()["result"]["account_state"] == "READY"
    assert any("DISARM" in msg["message"] for msg in sent)

    # Ops exposes execution_worker heartbeat and trade_execution read-only DB probe
    ops_resp = client.get("/v1/ops").json()
    assert ops_resp["execution_worker"]["freshness_status"] == "AVAILABLE"
    assert ops_resp["databases"]["trade_execution"]["status"] == "AVAILABLE"
    assert ops_resp["databases"]["trade_execution"]["read_only"] is True


def test_utc_daily_loss_persists_across_restart_and_overdue_moves_to_manual_review(tmp_path):
    clock = [NOW]
    cfg = Config(tmp_path, trade_mode="SIMULATION", build_pin="daily-loss-restart")
    fixture = FixtureExchange(initial_cash=Decimal("10000"))
    worker = ExecutionWorker(cfg, now=lambda: clock[0], fixture=fixture, initial_cash=Decimal("10000"))

    # Register an opportunity that will expire before restart
    worker.register_pending_opportunity(
        action_id="opp-expire-1",
        episode_id="ep-expire-1",
        revision=1,
        symbol="BTCUSDT",
        direction="LONG",
        expires_ms=clock[0] + 1_000,
    )

    # Open a position and simulate a >3.5% MTM loss to trigger UTC daily-loss D1 lock
    res = worker.execute_command(
        command_id="cmd-dl-1",
        idempotency_key="idem-dl-1",
        command_type="CONFIRM",
        payload={
            "confirm": True,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "order_type": "MARKET",
            "entry_price": "65000",
            "stop_price": "60000",
            "current_price": "65000",
            "quantity": "0.01",
            "leverage": "3",
            "margin_mode": "ISOLATED",
            "strategy_id": "B2_TREND_SETUP_V1",
            "requested_risk_fraction": "0.005",
            "simulate_fill": True,
        },
    )
    assert res["accepted"] is True

    # Crash mark from 65000 -> 25000 (-400 USDT on 0.01 BTC = -4.0% NAV > 3.5% D1 limit)
    clock[0] += 2_000
    dl = worker.evaluate_mark_and_daily_loss({"BTCUSDT": Decimal("25000")})
    assert dl["tier"] == "D1" and dl["triggered"] is True
    assert worker.engine.account_state == AccountState.REDUCE_ONLY
    assert worker.engine.daily_loss_triggered is True

    # Simulate process restart on the SAME UTC day: daily-loss lock MUST persist & overdue action -> MANUAL_REVIEW
    clock[0] += 2_000
    restarted = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        fixture=fixture,
        initial_cash=Decimal("10000"),
        auto_bootstrap=False,
    )
    restarted.engine.last_marks["BTCUSDT"] = Decimal("25000")
    rec = restarted.recover_on_restart()
    assert rec.zero_diff is True
    assert restarted.engine.daily_loss_triggered is True
    assert restarted.engine.account_state == AccountState.REDUCE_ONLY

    snap = ExecutionReader(cfg.execution_db).read_snapshot()
    assert snap is not None
    pending_map = {r["action_id"]: r["status"] for r in snap["pending_user_actions"]}
    assert pending_map["opp-expire-1"] == "MANUAL_REVIEW"


def test_e2e_loopback_simulation_commands_and_execution_changed_sse(tmp_path):
    clock = [NOW]
    cfg = Config(tmp_path, trade_mode="SIMULATION", poll_seconds=0.1, build_pin="loopback-s2")
    worker = ExecutionWorker(cfg, now=lambda: clock[0], initial_cash=Decimal("10000"))
    app = create_app(cfg, now=lambda: clock[0], execution_worker=worker)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            ws="none",
            lifespan="off",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started

        # Frictionless LOCAL_LOOPBACK (no Authorization header needed!)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            with client.stream("GET", "/v1/events") as stream:
                assert stream.status_code == 200
                lines = stream.iter_lines()
                first = []
                for line in lines:
                    if not line and first:
                        break
                    if line and not line.startswith(":"):
                        first.append(line)
                cursor = next(line[4:] for line in first if line.startswith("id: "))

            # Submit SIMULATION CONFIRM command over loopback
            clock[0] += 1_000
            cmd = client.post(
                "/v1/commands",
                json={
                    "idempotency_key": "loopback-sim-1",
                    "command_type": "CONFIRM",
                    "confirm": True,
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "order_type": "POST_ONLY_TTL",
                    "entry_price": "65000",
                    "stop_price": "63000",
                    "current_price": "65000",
                    "leverage": "3",
                    "margin_mode": "ISOLATED",
                    "strategy_id": "B2_TREND_SETUP_V1",
                    "requested_risk_fraction": "0.005",
                    "simulate_fill": True,
                },
            )
            assert cmd.status_code == 200 and cmd.json()["result"]["status"] == "FILLED"

            # Reconnect SSE with Last-Event-ID and confirm execution_changed arrives!
            with client.stream("GET", "/v1/events", headers={"Last-Event-ID": cursor}) as stream2:
                seen_events: list[str] = []
                for line in stream2.iter_lines():
                    if line.startswith("event: "):
                        seen_events.append(line[7:])
                        if "execution_changed" in seen_events:
                            break
                assert "execution_changed" in seen_events

            # Verify GET /v1/execution reflects fill & lift
            ex = client.get("/v1/execution").json()
            assert ex["freshness_status"] == "AVAILABLE"
            assert len(ex["fills"]) == 1
            assert ex["execution_lift"]["sample_count"] == 1
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()


def test_offline_backup_restore_and_exec08_rehearsal(tmp_path):
    report = run_offline_rehearsal(tmp_path / "rehearsal")
    assert report["passed"] is True
    assert report["exec08_recovery"]["zero_diff"] is True
    assert report["exec08_recovery"]["steps_passed"] == 7
    assert report["ledger_conserved"] is True
    assert report["overdue_pending_status"] == "MANUAL_REVIEW"
    assert report["restored_receipts"] == ["ATTEMPTED", "HUMAN_ACTION"]
    assert report["execution_lift_samples"] == 1


def test_p1_s2_01_kill_switch_disarm_persists_across_restart_and_preserves_integrity_halts(tmp_path):
    """P1-S2-01: Disarming manual Kill Switch persists across restart without clearing integrity halts."""
    clock = [NOW]
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    fixture = FixtureExchange(initial_cash=Decimal("10000"))
    worker = ExecutionWorker(cfg, now=lambda: clock[0], fixture=fixture)

    # 1. Arm manual Kill Switch -> HALTED
    arm_res = worker.execute_command(
        command_id="cmd-arm-1",
        idempotency_key="p1-arm-1",
        command_type="ARM_KILL_SWITCH",
        payload={"confirm": True, "reason": "MANUAL_TEST"},
    )
    assert arm_res["accepted"] is True
    assert worker.engine.account_state is AccountState.HALTED
    assert "MANUAL_KILL_SWITCH" in worker.engine.sticky_halt_reasons

    # 2. Restart while armed -> sticky halt MUST persist
    clock[0] += 1_000
    worker_restarted_armed = ExecutionWorker(cfg, now=lambda: clock[0], fixture=fixture)
    assert worker_restarted_armed.engine.account_state is AccountState.HALTED
    assert "MANUAL_KILL_SWITCH" in worker_restarted_armed.engine.sticky_halt_reasons

    # 3. Disarm manual Kill Switch -> READY
    clock[0] += 1_000
    disarm_res = worker_restarted_armed.execute_command(
        command_id="cmd-disarm-1",
        idempotency_key="p1-disarm-1",
        command_type="DISARM_KILL_SWITCH",
        payload={"confirm": True, "reason": "OWNER_CLEAR"},
    )
    assert disarm_res["accepted"] is True
    assert disarm_res["status"] == "KILL_SWITCH_DISARMED"
    assert disarm_res["kill_switch_armed"] is False
    assert worker_restarted_armed.engine.account_state is AccountState.READY

    # 4. Restart AFTER disarm -> MUST remain READY (never resurrect old MANUAL_KILL_SWITCH halt)
    clock[0] += 1_000
    worker_restarted_clean = ExecutionWorker(cfg, now=lambda: clock[0], fixture=fixture)
    assert worker_restarted_clean.engine.account_state is AccountState.READY
    assert "MANUAL_KILL_SWITCH" not in worker_restarted_clean.engine.sticky_halt_reasons

    # 5. Co-existing non-manual integrity halt MUST NOT be cleared by DISARM_KILL_SWITCH
    clock[0] += 1_000
    worker_restarted_clean.execute_command(
        command_id="cmd-arm-2",
        idempotency_key="p1-arm-2",
        command_type="ARM_KILL_SWITCH",
        payload={"confirm": True, "reason": "SECOND_ARM"},
    )
    worker_restarted_clean.engine._trigger_halt(
        reason="LEDGER_NON_CONSERVATION",
        now_ns=clock[0] * 1_000_000,
        detail="simulated integrity breach",
    )
    clock[0] += 1_000
    blocked_disarm = worker_restarted_clean.execute_command(
        command_id="cmd-disarm-2",
        idempotency_key="p1-disarm-2",
        command_type="DISARM_KILL_SWITCH",
        payload={"confirm": True, "reason": "TRY_DISARM_INTEGRITY"},
    )
    assert blocked_disarm["accepted"] is False
    assert blocked_disarm["status"] == "STILL_HALTED"
    assert blocked_disarm["kill_switch_armed"] is True
    assert blocked_disarm["account_state"] == "HALTED"
    assert "LEDGER_NON_CONSERVATION" in blocked_disarm["sticky_halt_reasons"]
    assert "MANUAL_KILL_SWITCH" not in blocked_disarm["sticky_halt_reasons"]


def test_p1_s2_02_out_of_process_worker_poll_idempotency_and_api_replay(tmp_path):
    """P1-S2-02: Out-of-process worker executes each PENDING command strictly once and API replay syncs result."""
    clock = [NOW]
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    fixture = FixtureExchange(initial_cash=Decimal("10000"))

    # API runs without in-process worker; commands are queued as PENDING in terminal_app.sqlite.
    app = create_app(cfg, now=lambda: clock[0], execution_worker=None)
    client = TestClient(app)
    worker = ExecutionWorker(cfg, now=lambda: clock[0], fixture=fixture)

    cmd_body = {
        "idempotency_key": "oop-confirm-1",
        "command_type": "CONFIRM",
        "confirm": True,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "order_type": "POST_ONLY_TTL",
        "entry_price": "65000",
        "stop_price": "63000",
        "current_price": "65000",
        "leverage": "3",
        "margin_mode": "ISOLATED",
        "strategy_id": "B2_TREND_SETUP_V1",
        "requested_risk_fraction": "0.005",
        "simulate_fill": True,
    }
    first = client.post("/v1/commands", json=cmd_body)
    assert first.status_code == 202
    assert first.json()["command_status"] == "PENDING"

    # First poll executes strictly once
    polled1 = worker.poll_terminal_commands(app.state.store)
    assert len(polled1) == 1
    assert polled1[0]["accepted"] is True
    assert polled1[0]["status"] == "FILLED"
    assert len(fixture.fills()) == 1

    # Repeated polls MUST skip already-executed idempotency_key (zero duplicate orders/fills)
    polled2 = worker.poll_terminal_commands(app.state.store)
    polled3 = worker.poll_terminal_commands(app.state.store)
    assert polled2 == []
    assert polled3 == []
    assert len(fixture.fills()) == 1

    # Direct execute_command replay is also idempotent
    direct_replay = worker.execute_command(
        command_id="ignored-new-id",
        idempotency_key="oop-confirm-1",
        command_type="CONFIRM",
        payload=cmd_body,
    )
    assert direct_replay["idempotent_replay"] is True
    assert direct_replay["status"] == "FILLED"
    assert len(fixture.fills()) == 1

    # API idempotent replay syncs real PROCESSED result from ExecutionReader
    api_replay = client.post("/v1/commands", json=cmd_body)
    assert api_replay.status_code == 200
    body = api_replay.json()
    assert body["idempotent_replay"] is True
    assert body["command_status"] == "PROCESSED"
    assert body["result"]["status"] == "FILLED"


def test_p0_s2_03_atomic_command_commit_both_directions_and_api_replay(tmp_path):
    """P0-S2-03: Interrupted commit rolls back receipt + ledger + state atomically for ARM & DISARM and API replay."""
    import hashlib
    from unittest.mock import patch

    from quant_api.terminal_store import TerminalStore

    def _enqueue(store: TerminalStore, key: str, command_type: str, ts: int) -> None:
        body = {"command_type": command_type, "confirm": True, "idempotency_key": key}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        created, _ = store.enqueue_command(
            idempotency_key=key,
            command_type=command_type,
            schema_version="INFRA20_CMD_V1",
            payload_sha256=digest,
            payload=body,
            submitted_by="test",
            submitted_ms=ts,
        )
        assert created

    # Test both directions (ARM_KILL_SWITCH and DISARM_KILL_SWITCH) across two commit boundaries
    # (sync_ledger failure and record_command_execution failure).
    for direction, expected_state, expected_status in (
        ("ARM_KILL_SWITCH", "HALTED", "KILL_SWITCH_ARMED"),
        ("DISARM_KILL_SWITCH", "READY", "KILL_SWITCH_DISARMED"),
    ):
        for fail_method in ("sync_ledger", "record_command_execution"):
            case_dir = tmp_path / f"{direction}_{fail_method}"
            cfg = Config(case_dir, trade_mode="SIMULATION")
            clock = [NOW]
            term = TerminalStore(cfg.terminal_db)

            def _restart(c=cfg, clk=clock):
                clk[0] += 1_000
                return ExecutionWorker(c, now=lambda: clk[0])

            worker = _restart()
            if direction == "DISARM_KILL_SWITCH":
                _enqueue(term, "setup-arm", "ARM_KILL_SWITCH", NOW + 1)
                assert worker.poll_terminal_commands(term)[0]["accepted"] is True
                assert worker.engine.account_state is AccountState.HALTED

            target_key = f"target-{direction}-{fail_method}"
            _enqueue(term, target_key, direction, NOW + 2)
            with (
                patch.object(
                    worker.store,
                    fail_method,
                    side_effect=OSError(f"synthetic {fail_method} failure"),
                ),
                pytest.raises(OSError),
            ):
                worker.poll_terminal_commands(term)

            # In-memory worker MUST fail closed and refuse new risk/commands before recovery.
            assert worker.persistence_uncertain is True
            assert worker.poll_terminal_commands(term) == []
            blocked = worker.execute_command(
                command_id="blocked-after-fail",
                idempotency_key="blocked-after-fail",
                command_type="CONFIRM",
                payload={"confirm": True},
            )
            assert blocked["accepted"] is False
            assert blocked["reason"] == "PERSISTENCE_RECOVERY_REQUIRED"

            # Neither receipt nor ledger mutation leaked to disk.
            reader = ExecutionReader(cfg.execution_db)
            assert reader.get_command_execution(target_key) is None

            # Restart recovers prior durable state, then repoll executes the command cleanly once.
            worker = _restart()
            assert worker.engine.account_state.value == (
                "READY" if direction == "ARM_KILL_SWITCH" else "HALTED"
            )
            repoll = worker.poll_terminal_commands(term)
            assert len(repoll) == 1
            assert repoll[0]["accepted"] is True
            assert repoll[0]["status"] == expected_status
            assert worker.engine.account_state.value == expected_state

            # Persisted receipt matches recovered durable state after another restart.
            rec = reader.get_command_execution(target_key)
            assert rec is not None and rec["status"] == "PROCESSED"
            assert rec["result"]["status"] == expected_status
            worker_after = _restart()
            assert worker_after.engine.account_state.value == expected_state
            assert worker_after.poll_terminal_commands(term) == []

    # In-process API failure returns 503 without false PROCESSED; after recovery + repoll, API replay syncs true result.
    api_dir = tmp_path / "api_atomic"
    api_cfg = Config(api_dir, trade_mode="SIMULATION")
    api_clock = [NOW]
    api_worker = ExecutionWorker(api_cfg, now=lambda: api_clock[0])
    app = create_app(api_cfg, now=lambda: api_clock[0], execution_worker=api_worker)
    client = TestClient(app)

    arm_payload = {
        "idempotency_key": "api-atomic-arm",
        "command_type": "ARM_KILL_SWITCH",
        "confirm": True,
        "reason": "ATOMIC_API_TEST",
    }
    with patch.object(api_worker.store, "sync_ledger", side_effect=OSError("disk interrupted")):
        res_fail = client.post("/v1/commands", json=arm_payload)
    assert res_fail.status_code == 503
    assert res_fail.json()["reason"] == "PERSISTENCE_COMMIT_FAILED"
    assert res_fail.json()["command_status"] == "PENDING"
    assert ExecutionReader(api_cfg.execution_db).get_command_execution("api-atomic-arm") is None

    # Replay BEFORE worker recovery MUST NOT fabricate PROCESSED.
    pre_rec_replay = client.post("/v1/commands", json=arm_payload)
    assert pre_rec_replay.status_code == 200
    assert pre_rec_replay.json()["command_status"] == "PENDING"
    assert pre_rec_replay.json()["result"] is None

    # Recover worker, poll pending command, then API replay syncs true PROCESSED/HALTED state.
    api_clock[0] += 1_000
    api_worker.recover_on_restart()
    assert api_worker.persistence_uncertain is False
    polled = api_worker.poll_terminal_commands(app.state.store)
    assert len(polled) == 1 and polled[0]["status"] == "KILL_SWITCH_ARMED"
    post_rec_replay = client.post("/v1/commands", json=arm_payload)
    assert post_rec_replay.status_code == 200
    assert post_rec_replay.json()["idempotent_replay"] is True
    assert post_rec_replay.json()["command_status"] == "PROCESSED"
    assert post_rec_replay.json()["result"]["status"] == "KILL_SWITCH_ARMED"


def test_p1_s2_04_fifo_paginated_backlog_equal_timestamps_and_restart_without_retries(tmp_path):
    """P1-S2-04: Backlog >2 pages with equal timestamps drains deterministically in FIFO order across restart."""
    import hashlib

    from quant_api.terminal_store import TerminalStore

    cfg = Config(tmp_path / "backlog", trade_mode="SIMULATION")
    clock = [NOW]
    term = TerminalStore(cfg.terminal_db)

    def _enqueue(key: str, command_type: str, ts: int) -> None:
        body = {"command_type": command_type, "confirm": True, "idempotency_key": key}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        created, _ = term.enqueue_command(
            idempotency_key=key,
            command_type=command_type,
            schema_version="INFRA20_CMD_V1",
            payload_sha256=digest,
            payload=body,
            submitted_by="test",
            submitted_ms=ts,
        )
        assert created

    # 125 commands (> 2 pages of 50), with equal timestamps inside batches and ARM first + DISARM last.
    _enqueue("fifo-000-arm", "ARM_KILL_SWITCH", NOW)
    for i in range(1, 124):
        # Intentionally share equal timestamps across groups of 25 commands to verify (submitted_ms, rowid) tie-breaking.
        _enqueue(f"fifo-{i:03d}-snooze", "SNOOZE", NOW + (i // 25))
    _enqueue("fifo-124-disarm", "DISARM_KILL_SWITCH", NOW + 4)

    worker = ExecutionWorker(cfg, now=lambda: clock[0])

    # Page 1: oldest 50 executed (ARM_KILL_SWITCH executed FIRST -> account HALTED)
    p1 = worker.poll_terminal_commands(term, max_commands=50, page_size=50)
    assert len(p1) == 50
    assert p1[0]["status"] == "KILL_SWITCH_ARMED"
    assert worker.store.get_command_execution("fifo-000-arm") is not None
    assert worker.engine.account_state is AccountState.HALTED

    # Page 2: next 50 unprocessed commands executed cleanly
    clock[0] += 1_000
    p2 = worker.poll_terminal_commands(term, max_commands=50, page_size=50)
    assert len(p2) == 50
    assert worker.engine.account_state is AccountState.HALTED

    # Restart worker WITHOUT any client resubmissions -> drains final 25 (ending with DISARM -> READY)
    clock[0] += 1_000
    worker2 = ExecutionWorker(cfg, now=lambda: clock[0])
    assert worker2.engine.account_state is AccountState.HALTED
    p3 = worker2.poll_terminal_commands(term, max_commands=50, page_size=50)
    assert len(p3) == 25
    assert p3[-1]["status"] == "KILL_SWITCH_DISARMED"
    assert worker2.engine.account_state is AccountState.READY

    # Subsequent poll does zero duplicate work; terminal_app.sqlite single-writer ownership untouched (still 125 PENDING).
    p4 = worker2.poll_terminal_commands(term, max_commands=50, page_size=50)
    assert p4 == []
    assert len(term.list_commands(status="PENDING", limit=500)) == 125
    assert worker2.store.get_command_execution("fifo-124-disarm") is not None


def test_p0_s2_03_r3_quarantined_engine_blocks_intervening_writes_and_recovers_cleanly(tmp_path):
    """P0-S2-03 R3: After receipt commit rollback, intervening mark/opportunity writes are quarantined and retry works once after recovery."""
    for op in ("ARM", "DISARM"):
        for path in ("restart", "mark", "opportunity", "in_process_reconcile"):
            cfg = Config(tmp_path / f"{op}-{path}", trade_mode="SIMULATION")
            clock = [NOW]

            def _boot(c=cfg, clk=clock):
                clk[0] += 1_000
                return ExecutionWorker(c, now=lambda: clk[0])

            worker = _boot()

            def _run_cmd(w: ExecutionWorker, kind: str, clk=clock):
                clk[0] += 100
                return w.execute_command(
                    command_id=kind,
                    idempotency_key=kind,
                    command_type=f"{kind}_KILL_SWITCH",
                    payload={"confirm": True},
                )

            if op == "DISARM":
                assert _run_cmd(worker, "ARM")["accepted"] is True

            expected_pre = "READY" if op == "ARM" else "HALTED"
            expected_post = "HALTED" if op == "ARM" else "READY"
            assert worker.engine.account_state.value == expected_pre
            prior_events = [e.event_kind for e in worker.store.load_ledger().risk_state_events]

            # Abort strictly at final receipt INSERT inside commit_atomic.
            with worker.store.write() as db:
                db.execute(
                    "CREATE TRIGGER fail_receipt BEFORE INSERT ON command_executions "
                    "BEGIN SELECT RAISE(ABORT, 'receipt unavailable'); END"
                )
            with pytest.raises(sqlite3.IntegrityError, match="receipt unavailable"):
                _run_cmd(worker, op)
            with worker.store.write() as db:
                db.execute("DROP TRIGGER fail_receipt")

            assert worker.persistence_uncertain is True
            assert [e.event_kind for e in worker.store.load_ledger().risk_state_events] == prior_events
            assert worker.store.get_command_execution(op) is None

            # Quarantined engine MUST refuse even recovery-flagged flush without rebuild.
            with pytest.raises(PersistenceQuarantineError, match="QUARANTINED_ENGINE_PERSIST_FORBIDDEN"):
                worker._persist_snapshot(allow_recovery=True)

            # Normal commands remain blocked while quarantined.
            blocked = _run_cmd(worker, op)
            assert blocked["accepted"] is False
            assert blocked["reason"] == "PERSISTENCE_RECOVERY_REQUIRED"

            # Intervening mark evaluation or opportunity registration MUST fail closed before any write.
            clock[0] += 100
            if path == "mark":
                with pytest.raises(PersistenceQuarantineError, match="PERSISTENCE_RECOVERY_REQUIRED"):
                    worker.evaluate_mark_and_daily_loss({"BTCUSDT": "65000"})
            elif path == "opportunity":
                with pytest.raises(PersistenceQuarantineError, match="PERSISTENCE_RECOVERY_REQUIRED"):
                    worker.register_pending_opportunity(
                        action_id="blocked-opp",
                        episode_id="ep-blocked",
                        revision=1,
                        symbol="BTCUSDT",
                        direction="LONG",
                        expires_ms=clock[0] + 60_000,
                    )
                snap = ExecutionReader(cfg.execution_db).read_snapshot()
                assert snap is not None and snap["pending_user_actions"] == []

            # Zero uncommitted events leaked to SQLite.
            assert [e.event_kind for e in worker.store.load_ledger().risk_state_events] == prior_events
            assert worker.store.get_command_execution(op) is None

            # Recover via fresh restart OR in-process TRIGGER_RECONCILE; prior committed state MUST hold.
            if path == "in_process_reconcile":
                clock[0] += 100
                rec_res = worker.execute_command(
                    command_id="recover-reconcile",
                    idempotency_key="recover-reconcile",
                    command_type="TRIGGER_RECONCILE",
                    payload={},
                )
                assert rec_res["accepted"] is True
                assert rec_res["final_account_state"] == expected_pre
                assert rec_res["zero_diff"] is (expected_pre == "READY")
                assert worker.persistence_uncertain is False
                recovered_worker = worker
            else:
                recovered_worker = _boot()

            assert recovered_worker.engine.account_state.value == expected_pre
            assert recovered_worker.store.get_command_execution(op) is None

            # Retrying the failed command once succeeds atomically and survives another restart.
            retry_res = _run_cmd(recovered_worker, op)
            assert retry_res["accepted"] is True
            assert recovered_worker.engine.account_state.value == expected_post
            rec = ExecutionReader(cfg.execution_db).get_command_execution(op)
            assert rec is not None and rec["status"] == "PROCESSED"

            final_worker = _boot()
            assert final_worker.engine.account_state.value == expected_post


def test_p2_recovery_overdue_count_consistent_across_first_call_and_same_key_replay(tmp_path):
    """Astra R3 P2 advisory: in-process TRIGGER_RECONCILE records overdue count atomically so first call and replay match."""
    clock = [NOW]
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    worker = ExecutionWorker(cfg, now=lambda: clock[0])

    def _cmd(kind: str):
        clock[0] += 1_000
        return worker.execute_command(
            command_id=kind,
            idempotency_key=kind,
            command_type=kind,
            payload={"confirm": True},
        )

    assert _cmd("ARM_KILL_SWITCH")["accepted"] is True
    worker.register_pending_opportunity(
        action_id="overdue-1",
        episode_id="ep-overdue",
        revision=1,
        symbol="BTCUSDT",
        direction="LONG",
        expires_ms=clock[0] + 500,
    )

    with worker.store.write() as db:
        db.execute(
            "CREATE TRIGGER abort_receipt BEFORE INSERT ON command_executions "
            "BEGIN SELECT RAISE(ABORT, 'receipt unavailable'); END"
        )
    for k in ("DISARM_KILL_SWITCH", "TRIGGER_RECONCILE"):
        with pytest.raises(sqlite3.IntegrityError, match="receipt unavailable"):
            _cmd(k)
        assert worker.persistence_uncertain is True
    with worker.store.write() as db:
        db.execute("DROP TRIGGER abort_receipt")

    first = _cmd("TRIGGER_RECONCILE")
    replay = _cmd("TRIGGER_RECONCILE")
    assert worker.persistence_uncertain is False
    assert first["final_account_state"] == "HALTED"
    assert first["overdue_moved_to_manual_review"] == 1
    assert replay["idempotent_replay"] is True
    assert replay["overdue_moved_to_manual_review"] == 1
    with worker.store.read() as db:
        status = db.execute(
            "SELECT status FROM pending_user_actions WHERE action_id='overdue-1'"
        ).fetchone()[0]
    assert status == "MANUAL_REVIEW"


def test_gap1_ntfy_payload_key_rev_and_gap3_cli_ntfy_wiring(tmp_path):
    """Gap 1 & Gap 3: ntfy message includes key/rev for Android DEVICE_RECEIPT and CLI wires private ntfy via env token."""
    from quant_api.app import build_cli_parser
    from quant_api.execution_worker import build_worker_cli_parser
    from quant_api.push.notifier import Notification, OfflineNoopPushAdapter
    from quant_api.push.ntfy import ntfy_config_kwargs_from_args, resolve_cli_push_adapter

    # Gap 1: Notification.body() & NtfyPushAdapter payload carry opaque key=<dedupe_key> rev=<revision>
    crit = Notification(Severity.CRITICAL, "ks_42", 2, NOW + 60_000, "KILL_SWITCH")
    assert "key=ks_42" in crit.body() and "rev=2" in crit.body()
    sent: list[dict] = []
    adapter = _mock_ntfy_adapter(sent)
    ack = adapter.send(crit)
    assert ack == "ack-1"
    assert len(sent) == 1
    assert "key=ks_42" in sent[0]["message"] and "rev=2" in sent[0]["message"]

    # Gap 3: API & worker CLI parsers default to OfflineNoopPushAdapter when --ntfy-base-url omitted
    api_default_args = build_cli_parser().parse_args(["--state-root", str(tmp_path)])
    worker_default_args = build_worker_cli_parser().parse_args(["--state-root", str(tmp_path)])
    assert ntfy_config_kwargs_from_args(api_default_args) == {}
    assert ntfy_config_kwargs_from_args(worker_default_args) == {}
    cfg_default = Config(tmp_path)
    assert isinstance(resolve_cli_push_adapter(cfg_default, environ={}), OfflineNoopPushAdapter)

    # Gap 3: Explicit --ntfy-base-url + --ntfy-token-env wires NtfyPushAdapter (fails closed if env missing)
    api_args = build_cli_parser().parse_args(
        [
            "--state-root",
            str(tmp_path),
            "--ntfy-base-url",
            "https://ntfy.private.invalid",
            "--ntfy-token-env",
            "MY_NTFY_TOK",
            "--ntfy-topic-critical",
            "q-crit",
            "--ntfy-topic-opportunity",
            "q-opp",
            "--ntfy-topic-info",
            "q-info",
        ]
    )
    ntfy_cfg = Config(tmp_path, **ntfy_config_kwargs_from_args(api_args))
    with pytest.raises(ValueError, match="NTFY_TOKEN_ENV_MISSING:MY_NTFY_TOK"):
        resolve_cli_push_adapter(ntfy_cfg, token_env=api_args.ntfy_token_env, environ={})

    cli_sent: list[dict] = []
    mock_transport = httpx.MockTransport(
        lambda req: (
            cli_sent.append(json.loads(req.content))
            or httpx.Response(
                200,
                json={"event": "message", "topic": json.loads(req.content)["topic"], "id": "cli-ack-1"},
            )
        )
    )
    resolved = resolve_cli_push_adapter(
        ntfy_cfg,
        token_env=api_args.ntfy_token_env,
        environ={"MY_NTFY_TOK": "env-secret-token"},
        transport=mock_transport,
    )
    assert isinstance(resolved, NtfyPushAdapter)
    assert resolved.send(crit) == "cli-ack-1"
    assert cli_sent[0]["topic"] == "q-crit"
    assert "key=ks_42 rev=2" in cli_sent[0]["message"]