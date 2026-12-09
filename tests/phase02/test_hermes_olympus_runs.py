"""Offline Native Runs contract tests for Hermes v1.0.0 Olympus."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from quant_agent_bridge import hermes_runs_client as hrc

REPO_ROOT = Path(__file__).resolve().parents[2]
OLYMPUS_COMMIT = "2e0157dd930767521e3f9ed1a7f61a7b59a0576d"


def _make_cred_dir(tmp_path: Path, token: str = "olympus_test_token_0123456789") -> Path:
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(mode=0o700)
    cred_dir.chmod(0o700)
    cred_file = cred_dir / hrc.CREDENTIAL_NAME
    cred_file.write_text(token + "\n", encoding="ascii")
    cred_file.chmod(0o600)
    return cred_dir


def test_runs_client_pinned_to_olympus_commit_and_matches_source_pins():
    assert hrc.SOURCE_REVISION == OLYMPUS_COMMIT
    assert hrc.HERMES_RUNS_CONTRACT_V1["source_revision"] == OLYMPUS_COMMIT
    pins = json.loads(
        (REPO_ROOT / "infrastructure/feishu-relay/patches/hermes-olympus-source-pins.json").read_text(
            encoding="utf-8"
        )
    )
    assert pins["hermes_commit"] == hrc.SOURCE_REVISION


def test_tiered_advisory_request_blocks_zero_tier():
    prompt = json.dumps({"routing_tier": "ZERO"}).encode("utf-8")
    with pytest.raises(hrc.RunsError, match="RUNS_TIER_ZERO_FORBIDDEN"):
        hrc.make_tiered_advisory_request(
            prompt, provider="gemini", model="gemini-4-hydrogen", routing_tier="ZERO"
        )
    req = hrc.make_tiered_advisory_request(
        prompt, provider="gemini", model="gemini-4-hydrogen", routing_tier="FAST"
    )
    assert req.session_key == hrc.ADVISORY_SESSION
    assert req.key.startswith("quant-v1-")


def test_olympus_loopback_runs_lifecycle_start_status_stop_and_telemetry(tmp_path):
    cred_dir = _make_cred_dir(tmp_path)
    run_id = "run_" + "a" * 32
    seen_headers: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/v1/runs":
                seen_headers["auth"] = self.headers.get("Authorization", "")
                seen_headers["idem"] = self.headers.get("Idempotency-Key", "")
                seen_headers["sess"] = self.headers.get("X-Hermes-Session-Key", "")
                payload = json.dumps({"run_id": run_id, "status": "started", "replayed": False}).encode()
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Hermes-Session-Key", seen_headers["sess"])
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == f"/v1/runs/{run_id}/stop":
                payload = json.dumps({"run_id": run_id, "status": "stopping"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self):
            if self.path == f"/v1/runs/{run_id}":
                payload = json.dumps({
                    "run_id": run_id,
                    "object": "hermes.run",
                    "status": "completed",
                    "session_id": "sess_olympus_01",
                    "output": "{\"thesis\":\"ok\"}",
                    "runtime": {"provider": "gemini", "model": "gemini-4-hydrogen", "route_source": "default"},
                    "usage": {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = hrc.HermesRunsClient(cred_dir, port=port)
        req = hrc.make_advisory_request(b"{\"fact\":1}", provider="gemini", model="gemini-4-hydrogen")
        from time import monotonic

        deadline = monotonic() + 5.0
        admitted = client.start(req, deadline=deadline)
        assert admitted == run_id
        assert seen_headers["auth"] == "Bearer olympus_test_token_0123456789"
        assert seen_headers["idem"] == req.key
        assert seen_headers["sess"] == hrc.ADVISORY_SESSION

        status = client.status(run_id, deadline=deadline)
        assert status["status"] == "completed"
        telemetry = hrc.normalized_telemetry(status)
        assert telemetry["provider"] == "gemini"
        assert telemetry["model"] == "gemini-4-hydrogen"
        assert telemetry["physical_session_id"] == "sess_olympus_01"
        assert telemetry["normalized"]["total_tokens"] == 150

        assert client.stop(run_id, deadline=deadline) == "STOP_REQUESTED"
    finally:
        server.shutdown()
        server.server_close()
