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
from quant_api.execution_worker import ExecutionWorker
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

