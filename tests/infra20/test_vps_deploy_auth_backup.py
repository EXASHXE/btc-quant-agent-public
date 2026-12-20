"""Offline tests for P1-A VPS deploy auth hardening, observer separation, 3-store backup & heartbeat."""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from quant_api.app import build_cli_runtime, create_app
from quant_api.auth import PROXY_FORWARDING_HEADERS
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from scripts.ops.rehearse_infra20_backup import run_offline_rehearsal

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_DIR = REPO_ROOT / "infrastructure" / "infra20"


def _load_heartbeat_module():
    path = INFRA_DIR / "quant_external_heartbeat.py"
    spec = importlib.util.spec_from_file_location("quant_external_heartbeat", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Proxy-Aware Mandatory Auth & Single-Writer Observer Enforcement
# ---------------------------------------------------------------------------


def test_config_require_auth_fails_closed_without_token(tmp_path):
    with pytest.raises(ValueError, match="REQUIRE_AUTH_NEEDS_API_TOKEN"):
        Config(tmp_path, require_auth=True)
    with pytest.raises(ValueError, match="INVALID_REQUIRE_AUTH"):
        Config(tmp_path, api_token="tok-123", require_auth="yes")  # type: ignore[arg-type]

    cfg = Config(tmp_path, api_token="tok-secret-1", require_auth=True)
    assert cfg.require_auth is True
    assert cfg.auth_mode == "BEARER_TOKEN"


def test_cli_require_auth_and_api_token_env_and_observer_separation(tmp_path):
    # Fails closed when --require-auth has no token
    with pytest.raises(SystemExit):
        build_cli_runtime(
            ["--state-root", str(tmp_path), "--require-auth"],
            environ={},
        )

    # Fails closed when --api-token-env points to an unset or blank env var
    with pytest.raises(SystemExit):
        build_cli_runtime(
            ["--state-root", str(tmp_path), "--require-auth", "--api-token-env", "QUANT_API_TOKEN"],
            environ={},
        )
    with pytest.raises(SystemExit):
        build_cli_runtime(
            ["--state-root", str(tmp_path), "--require-auth", "--api-token-env", "QUANT_API_TOKEN"],
            environ={"QUANT_API_TOKEN": "   "},
        )

    # Fails closed when both --api-token and --api-token-env are passed
    with pytest.raises(SystemExit):
        build_cli_runtime(
            [
                "--state-root",
                str(tmp_path),
                "--api-token",
                "inline",
                "--api-token-env",
                "QUANT_API_TOKEN",
            ],
            environ={"QUANT_API_TOKEN": "from-env"},
        )

    # Observer mode with --trade-mode SIMULATION --pilot-observer --require-auth --api-token-env
    cfg, _adapter, worker = build_cli_runtime(
        [
            "--state-root",
            str(tmp_path),
            "--trade-mode",
            "SIMULATION",
            "--pilot-observer",
            "--require-auth",
            "--api-token-env",
            "QUANT_API_TOKEN",
        ],
        environ={"QUANT_API_TOKEN": "env-only-secret-token"},
    )
    assert worker is None
    assert cfg.trade_mode == "SIMULATION"
    assert cfg.require_auth is True
    assert cfg.api_token == "env-only-secret-token"
    assert cfg.auth_mode == "BEARER_TOKEN"


@pytest.mark.parametrize(
    "header_name,header_value",
    [
        ("X-Forwarded-For", "100.64.0.42"),
        ("X-Forwarded-Host", "quant-vps.tail1234.ts.net"),
        ("X-Forwarded-Proto", "https"),
        ("Forwarded", "for=100.64.0.42;proto=https"),
        ("Tailscale-User-Login", "owner@example.com"),
        ("Tailscale-User-Name", "Owner"),
        ("X-Real-IP", "100.64.0.42"),
    ],
)
def test_proxy_headers_rejected_even_when_api_token_is_none(tmp_path, header_name, header_value):
    """Even with api_token=None on 127.0.0.1, proxied requests NEVER inherit LOCAL_LOOPBACK."""
    assert header_name.lower() in PROXY_FORWARDING_HEADERS
    cfg = Config(tmp_path, api_token=None, require_auth=False)
    app = create_app(cfg, now=lambda: 1_770_000_000_000)
    client = TestClient(app)

    # Unproxied loopback remains frictionless
    ok_res = client.get("/v1/ops")
    assert ok_res.status_code == 200

    # Any reverse-proxy / Tailscale forwarding header without Bearer -> 401 BEARER_REQUIRED
    denied_ops = client.get("/v1/ops", headers={header_name: header_value})
    assert denied_ops.status_code == 401
    assert denied_ops.json()["reason"] == "BEARER_REQUIRED"
    assert denied_ops.headers.get("www-authenticate") == "Bearer"

    denied_risk = client.get("/v1/risk", headers={header_name: header_value})
    assert denied_risk.status_code == 401
    assert denied_risk.json()["reason"] == "BEARER_REQUIRED"

    denied_sse = client.get("/v1/events", headers={header_name: header_value})
    assert denied_sse.status_code == 401
    assert denied_sse.json()["reason"] == "BEARER_REQUIRED"

    # A valid persistent device token in terminal_app.sqlite is still accepted through proxy headers
    device_token = app.state.store.issue("tailscale-phone", now_ms=1_770_000_000_000)
    authed = client.get(
        "/v1/ops",
        headers={header_name: header_value, "Authorization": f"Bearer {device_token}"},
    )
    assert authed.status_code == 200


def test_observer_require_auth_enforces_401_and_queues_commands_for_single_writer(tmp_path):
    """Observer API (worker=None, --require-auth) enforces 401 and queues commands for burn-in writer."""
    now_ms = [1_770_000_000_000]
    token = "vps-serve-secret-token-2026"
    cfg, adapter, worker = build_cli_runtime(
        [
            "--state-root",
            str(tmp_path),
            "--trade-mode",
            "SIMULATION",
            "--pilot-observer",
            "--require-auth",
            "--api-token-env",
            "QUANT_API_TOKEN",
        ],
        environ={"QUANT_API_TOKEN": token},
    )
    assert worker is None
    app = create_app(cfg, now=lambda: now_ms[0], push_adapter=adapter, execution_worker=worker)
    assert app.state.execution_worker is None
    client = TestClient(app)

    # Health reports BEARER_TOKEN + SIMULATION
    health = client.get("/v1/health")
    assert health.status_code == 200
    assert health.json()["auth_mode"] == "BEARER_TOKEN"
    assert health.json()["trade_mode"] == "SIMULATION"

    # Unauthenticated direct loopback & simulated Tailscale Serve proxied requests -> 401
    for hdrs in (
        {},
        {"Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "100.64.0.9"},
    ):
        for path in ("/v1/ops", "/v1/risk", "/v1/execution", "/v1/events"):
            r = client.get(path, headers=hdrs)
            assert r.status_code == 401
            assert r.json()["reason"] == "BEARER_REQUIRED"

    # Wrong token & query-string token -> 401
    assert client.get("/v1/ops", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    q_res = client.get(f"/v1/ops?token={token}")
    assert q_res.status_code == 401
    assert q_res.json()["reason"] == "QUERY_TOKEN_FORBIDDEN"

    # Authenticated request through simulated Tailscale Serve proxy -> 200
    auth_headers = {
        "Authorization": f"Bearer {token}",
        "Tailscale-User-Login": "owner@example.com",
        "X-Forwarded-For": "100.64.0.9",
        "X-Forwarded-Proto": "https",
    }
    assert client.get("/v1/ops", headers=auth_headers).status_code == 200

    # Observer queues /v1/commands into terminal_app.sqlite (202 QUEUED_FOR_WORKER) without writing execution DB
    assert not cfg.execution_db.exists()
    cmd_payload = {
        "idempotency_key": "obs-cmd-reconcile-1",
        "command_type": "TRIGGER_RECONCILE",
        "confirm": True,
    }
    queued = client.post("/v1/commands", json=cmd_payload, headers=auth_headers)
    assert queued.status_code == 202
    body = queued.json()
    assert body["command_status"] == "PENDING"
    assert body["result"]["status"] == "QUEUED_FOR_WORKER"
    assert not cfg.execution_db.exists()

    # Dedicated single-writer ExecutionWorker picks up and executes the queued command
    single_writer = ExecutionWorker(cfg, now=lambda: now_ms[0])
    processed = single_writer.poll_terminal_commands(app.state.store)
    assert len(processed) == 1
    assert processed[0]["accepted"] is True
    exec_rec = single_writer.store.get_command_execution("obs-cmd-reconcile-1")
    assert exec_rec is not None and exec_rec["status"] == "PROCESSED"

    # Idempotent replay through observer API now reflects worker's PROCESSED result
    replay = client.post("/v1/commands", json=cmd_payload, headers=auth_headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["command_status"] == "PROCESSED"


# ---------------------------------------------------------------------------
# 2. 3-Store SQLite Backup & Restore Consistency + EXEC-08 Recovery
# ---------------------------------------------------------------------------


def test_3store_backup_restore_zero_diff_and_checkpoint_alignment(tmp_path):
    report = run_offline_rehearsal(tmp_path / "rehearsal_3store")
    assert report["passed"] is True
    assert report["stores_verified"] == [
        "terminal_app",
        "trade_execution",
        "prospective_scorecard",
    ]
    br = report["backup_restore"]
    assert br["all_zero_diff"] is True
    for store_name in ("terminal_app", "trade_execution", "prospective_scorecard"):
        assert br["backup"][store_name]["integrity"] == "ok"
        assert br["backup"][store_name]["journal_mode"] == "delete"
        assert br["backup"][store_name]["mode"] == "0o600"
        assert br["restore"][store_name]["integrity"] == "ok"
        assert br["restore"][store_name]["journal_mode"] == "delete"
        assert br["restore"][store_name]["mode"] == "0o600"
        assert br["consistency"][store_name]["zero_diff"] is True
        assert br["consistency"][store_name]["diffs"] == []

    align = br["checkpoint_alignment"]
    assert align["identical"] is True
    assert align["restored"]["aligned"] is True
    slot = report["checkpoint_slot_ms"]
    assert align["restored"]["common_checkpoint_slot_ms"] == slot
    assert align["restored"]["terminal_burnin_last_slot_ms"] == slot
    assert align["restored"]["execution_pilot_last_ms"] == slot
    assert align["restored"]["scorecard_latest_cycle_ms"] == slot
    assert align["restored"]["scorecard_counts"]["observations"] > 0
    assert align["restored"]["scorecard_counts"]["states"] > 0
    assert align["restored"]["scorecard_counts"]["cycles"] > 0

    rec = report["exec08_recovery"]
    assert rec["zero_diff"] is True
    assert rec["steps_passed"] == 7
    assert rec["total_steps"] == 7
    assert rec["final_account_state"] == "READY"
    assert rec["uncovered_protection_qty"] == "0"
    assert rec["restored_pilot_last_ms"] == slot
    assert report["ledger_conserved"] is True
    assert report["overdue_pending_status"] == "MANUAL_REVIEW"


# ---------------------------------------------------------------------------
# 3. External Dead-Man Heartbeat Monitor (Offline Loopback Mock + Real API)
# ---------------------------------------------------------------------------


def test_external_heartbeat_checker_all_gates_against_loopback_mock():
    hb = _load_heartbeat_module()
    now_ms = 1_777_335_000_000
    expected_token = "hb-test-token-123"

    state: dict[str, Any] = {
        "health_status": 200,
        "health_body": {
            "schema_version": "INFRA20_V1",
            "as_of_ms": now_ms,
            "freshness_status": "AVAILABLE",
            "provenance": {"stores": ["quant_api"]},
            "liveness": "OK",
            "trade_mode": "SIMULATION",
            "auth_mode": "BEARER_TOKEN",
        },
        "ops_status": 200,
        "ops_body": {
            "schema_version": "INFRA20_V1",
            "as_of_ms": now_ms,
            "freshness_status": "AVAILABLE",
            "provenance": {"stores": ["radar_ops"]},
            "pilot_burnin": {
                "status": "HEALTHY",
                "updated_ms": now_ms - 5_000,
                "last_slot_ms": now_ms - 300_000,
                "latest_venue_slot_ms": now_ms - 300_000,
                "cursor_lag_slots": 0,
                "consecutive_errors": 0,
                "degraded_reason": None,
                "last_slot_mode": "LIVE",
                "live_slot_count": 10,
                "backfill_slot_count": 0,
                "pending_notifications": 0,
            },
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/v1/ops":
                if self.headers.get("Authorization") != f"Bearer {expected_token}":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"reason":"BEARER_REQUIRED"}')
                    return
                code, body = state["ops_status"], state["ops_body"]
            elif self.path == "/v1/health":
                code, body = state["health_status"], state["health_body"]
            else:
                code, body = 404, {"reason": "NOT_FOUND"}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Healthy -> exit 0
        res = hb.check_heartbeat(base_url, expected_token, now_ms=now_ms)
        assert res.ok is True and res.exit_code == hb.EXIT_OK

        # Missing token or bad scheme -> exit 2
        assert hb.check_heartbeat(base_url, "", now_ms=now_ms).exit_code == hb.EXIT_CONFIG_ERROR
        assert (
            hb.check_heartbeat("http://example.com:8765", expected_token, now_ms=now_ms).exit_code
            == hb.EXIT_CONFIG_ERROR
        )

        # Wrong token -> 401 -> exit 3
        bad_auth = hb.check_heartbeat(base_url, "wrong-token", now_ms=now_ms)
        assert bad_auth.exit_code == hb.EXIT_HTTP_ERROR
        assert bad_auth.reason == "OPS_HTTP_401"

        # Unhealthy liveness -> exit 4
        state["health_body"]["liveness"] = "DEGRADED"
        assert (
            hb.check_heartbeat(base_url, expected_token, now_ms=now_ms).exit_code
            == hb.EXIT_UNHEALTHY_LIVENESS
        )
        state["health_body"]["liveness"] = "OK"

        # Stale pilot_burnin.updated_ms -> exit 5
        state["ops_body"]["pilot_burnin"]["updated_ms"] = now_ms - 1_200_000
        assert (
            hb.check_heartbeat(
                base_url, expected_token, max_stale_sec=900, now_ms=now_ms
            ).exit_code
            == hb.EXIT_STALE_BURNIN
        )
        state["ops_body"]["pilot_burnin"]["updated_ms"] = now_ms - 5_000

        # Cursor lag exceeded -> exit 6
        state["ops_body"]["pilot_burnin"]["cursor_lag_slots"] = 13
        assert (
            hb.check_heartbeat(
                base_url, expected_token, max_lag_slots=12, now_ms=now_ms
            ).exit_code
            == hb.EXIT_LAG_EXCEEDED
        )
        state["ops_body"]["pilot_burnin"]["cursor_lag_slots"] = 0

        # Consecutive errors > 0 -> exit 7
        state["ops_body"]["pilot_burnin"]["consecutive_errors"] = 2
        assert (
            hb.check_heartbeat(base_url, expected_token, now_ms=now_ms).exit_code
            == hb.EXIT_CONSECUTIVE_ERRORS
        )
        state["ops_body"]["pilot_burnin"]["consecutive_errors"] = 0

        # CLI main() reads token from env var cleanly
        exit_code = hb.main(
            ["--base-url", base_url, "--token-env", "QUANT_API_TOKEN", "--max-stale-sec", "999999999", "--json"],
            environ={"QUANT_API_TOKEN": expected_token},
        )
        assert exit_code == hb.EXIT_OK
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_external_heartbeat_against_real_loopback_uvicorn_observer(tmp_path):
    """Verify heartbeat monitor against a real loopback uvicorn quant-api observer instance."""
    hb = _load_heartbeat_module()
    now_ms = int(time.time() * 1000)
    token = "loopback-uvicorn-hb-token"
    cfg = Config(tmp_path, trade_mode="SIMULATION", api_token=token, require_auth=True)
    app = create_app(cfg, now=lambda: now_ms, execution_worker=None)
    app.state.store.upsert_burnin_telemetry(
        updated_ms=now_ms - 10_000,
        last_slot_ms=now_ms - 300_000,
        latest_venue_slot_ms=now_ms - 300_000,
        cursor_lag_slots=0,
        venue_clock_offset_ms=5,
        venue_bracket_width_ms=10,
        consecutive_errors=0,
        degraded_reason=None,
        last_slot_mode="LIVE",
        increment_live=True,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                r = httpx.get(f"{base_url}/v1/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)

        # Unauthenticated proxied request -> 401
        r_unauth = httpx.get(
            f"{base_url}/v1/ops",
            headers={"Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "100.64.0.5"},
            timeout=2.0,
        )
        assert r_unauth.status_code == 401

        # Heartbeat check passes with exit 0
        hb_res = hb.check_heartbeat(base_url, token, max_stale_sec=900, max_lag_slots=12, now_ms=now_ms)
        assert hb_res.ok is True
        assert hb_res.exit_code == hb.EXIT_OK
        assert hb_res.details["auth_mode"] == "BEARER_TOKEN"
        assert hb_res.details["trade_mode"] == "SIMULATION"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


# ---------------------------------------------------------------------------
# 4. Deployment Template Static Contract Verification
# ---------------------------------------------------------------------------


def test_vps_deployment_templates_meet_security_and_single_writer_contracts():
    burnin_unit = (INFRA_DIR / "quant-pilot-burnin.service").read_text(encoding="utf-8")
    observer_unit = (INFRA_DIR / "quant-api-observer.service").read_text(encoding="utf-8")
    ts_doc = (INFRA_DIR / "tailscale-serve.md").read_text(encoding="utf-8")

    # Burn-in unit: single-writer SIMULATION loop, --allow-holdout-warmup NOT enabled in ExecStart
    assert "quant_api.pilot1_feed" in burnin_unit
    assert "--loop" in burnin_unit
    assert "--trade-mode SIMULATION" in burnin_unit
    exec_lines_burnin = [
        line.strip()
        for line in burnin_unit.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert all("--allow-holdout-warmup" not in line for line in exec_lines_burnin)

    # Observer unit: loopback only, --pilot-observer, --require-auth, --api-token-env (no inline secret)
    assert "quant_api.app" in observer_unit
    assert "--host 127.0.0.1" in observer_unit
    assert "--trade-mode SIMULATION" in observer_unit
    assert "--pilot-observer" in observer_unit
    assert "--require-auth" in observer_unit
    assert "--api-token-env QUANT_API_TOKEN" in observer_unit
    exec_lines_obs = [
        line.strip()
        for line in observer_unit.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert all("--api-token " not in line and "--api-token=" not in line for line in exec_lines_obs)

    # Tailscale Serve guide: private Serve, 401 negative check + 200 positive check
    assert "tailscale serve" in ts_doc
    assert "401" in ts_doc
    assert "200" in ts_doc
    assert "QUANT_API_TOKEN" in ts_doc
