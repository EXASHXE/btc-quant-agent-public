"""Offline tests for H5: env examples, VPS preflight checker, T1-T6 auditor, Android guard."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_DIR = REPO_ROOT / "infrastructure" / "infra20"


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


preflight_vps_deploy = _load_script_module(
    "preflight_vps_deploy", INFRA_DIR / "preflight_vps_deploy.py"
)
qualify_android_t1_t6 = _load_script_module(
    "qualify_android_t1_t6", INFRA_DIR / "qualify_android_t1_t6.py"
)


def _make_fake_fetcher(overrides: Mapping[str, tuple[int, bytes]] | None = None):
    ov = overrides or {}

    def fetcher(
        url: str,
        headers: Mapping[str, str],
        timeout_sec: float,
        read_body: bool = True,
    ) -> tuple[int, bytes]:
        if url in ov:
            return ov[url]
        if url.endswith("/v1/health"):
            return (
                200,
                json.dumps(
                    {
                        "liveness": "OK",
                        "auth_mode": "BEARER_TOKEN",
                        "trade_mode": "SIMULATION",
                    }
                ).encode("utf-8"),
            )
        if url.endswith("/v1/events"):
            return 401, b""
        if "token=leaked" in url:
            return 401, json.dumps({"reason": "QUERY_TOKEN_FORBIDDEN"}).encode("utf-8")
        if url.endswith("/v1/ops"):
            if headers.get("Authorization") == "Bearer valid-test-token":
                return 200, json.dumps({"freshness_status": "AVAILABLE"}).encode("utf-8")
            if "Tailscale-User-Login" in headers or "X-Forwarded-For" in headers:
                if "forged" in ov:
                    return ov["forged"]
                return 401, json.dumps({"reason": "BEARER_REQUIRED"}).encode("utf-8")
            return 401, json.dumps({"reason": "BEARER_REQUIRED"}).encode("utf-8")
        if url.endswith("/ntfy-health"):
            return 200, json.dumps({"healthy": True}).encode("utf-8")
        return 404, b""

    return fetcher


def _seed_terminal_db(
    db_path: Path,
    *,
    t1_include_human: bool = True,
    t2_include_device: bool = True,
    t6_fabricate_device: bool = False,
    t3_non_monotonic: bool = False,
) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE notifications (
            dedupe_key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            expiry_ms INTEGER NOT NULL,
            severity TEXT NOT NULL,
            PRIMARY KEY(dedupe_key, revision)
        )"""
    )
    conn.execute(
        """CREATE TABLE receipts (
            dedupe_key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            state TEXT NOT NULL,
            observed_ms INTEGER NOT NULL,
            evidence_id TEXT,
            PRIMARY KEY(dedupe_key, revision, state)
        )"""
    )
    conn.execute(
        """CREATE TABLE pilot1_notification_outbox (
            dedupe_key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY(dedupe_key, revision)
        )"""
    )

    def add_case(
        key: str,
        sev: str,
        states: list[tuple[str, int, str | None]],
        outbox_status: str = "DELIVERED",
    ) -> None:
        conn.execute("INSERT INTO notifications VALUES (?, 1, 2000000, ?)", (key, sev))
        for st, ts, ev in states:
            conn.execute("INSERT INTO receipts VALUES (?, 1, ?, ?, ?)", (key, st, ts, ev))
        conn.execute("INSERT INTO pilot1_notification_outbox VALUES (?, 1, ?)", (key, outbox_status))

    t1_states: list[tuple[str, int, str | None]] = [
        ("ATTEMPTED", 1000, None),
        ("PROVIDER_ACK", 1010, "ack-t1"),
        ("DEVICE_RECEIPT", 1020, "dev-t1"),
    ]
    if t1_include_human:
        t1_states.append(("HUMAN_ACTION", 1030, "hum-t1"))
    add_case("case-t1", "CRITICAL", t1_states)

    t2_states: list[tuple[str, int, str | None]] = [
        ("ATTEMPTED", 2000, None),
        ("PROVIDER_ACK", 2010, "ack-t2"),
    ]
    if t2_include_device:
        t2_states.append(("DEVICE_RECEIPT", 2020, "dev-t2"))
    add_case("case-t2", "CRITICAL", t2_states)

    add_case(
        "case-t3",
        "OPPORTUNITY",
        [
            ("ATTEMPTED", 3000, None),
            ("PROVIDER_ACK", 3050 if t3_non_monotonic else 3010, "ack-t3"),
            ("DEVICE_RECEIPT", 3020, "dev-t3"),
        ],
    )
    add_case(
        "case-t4",
        "CRITICAL",
        [
            ("ATTEMPTED", 4000, None),
            ("PROVIDER_ACK", 4010, "ack-t4"),
            ("DEVICE_RECEIPT", 4020, "dev-t4"),
        ],
    )
    add_case(
        "case-t5",
        "CRITICAL",
        [
            ("ATTEMPTED", 5000, None),
            ("PROVIDER_ACK", 5010, "ack-t5"),
            ("DEVICE_RECEIPT", 5020, "dev-t5"),
        ],
    )

    t6_states: list[tuple[str, int, str | None]] = [
        ("ATTEMPTED", 6000, None),
        ("PROVIDER_ACK", 6010, "ack-t6-opp"),
    ]
    if t6_fabricate_device:
        t6_states.append(("DEVICE_RECEIPT", 6020, "forged-t6"))
    add_case("case-t6-opp", "OPPORTUNITY", t6_states, outbox_status="EXPIRED")
    add_case(
        "case-t6-crit",
        "CRITICAL",
        [("ATTEMPTED", 6100, None), ("PROVIDER_ACK", 6110, "ack-t6-crit")],
        outbox_status="DELIVERED",
    )

    conn.commit()
    conn.close()

    return {
        "cases": {
            "T1": {"dedupe_key": "case-t1", "revision": 1, "expected_severity": "CRITICAL"},
            "T2": {"dedupe_key": "case-t2", "revision": 1, "expected_severity": "CRITICAL"},
            "T3": {"dedupe_key": "case-t3", "revision": 1, "expected_severity": "OPPORTUNITY"},
            "T4": {"dedupe_key": "case-t4", "revision": 1, "expected_severity": "CRITICAL"},
            "T5": {"dedupe_key": "case-t5", "revision": 1, "expected_severity": "CRITICAL"},
            "T6": {
                "notifications": [
                    {"dedupe_key": "case-t6-opp", "revision": 1, "expected_severity": "OPPORTUNITY"},
                    {"dedupe_key": "case-t6-crit", "revision": 1, "expected_severity": "CRITICAL"},
                ]
            },
        }
    }


def test_env_examples_safe_defaults() -> None:
    for fname in ("api.env.example", "pilot.env.example"):
        path = INFRA_DIR / "env.example" / fname
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "TRADE_MODE=DISABLED" in text
        # Must not pass --allow-holdout-warmup as an active setting
        active_lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert all("allow-holdout-warmup" not in line for line in active_lines)
        assert all("ghp_" not in line and "sk-" not in line for line in active_lines)


def test_preflight_vps_deploy_pass_and_distinct_exit_codes(tmp_path: Path) -> None:
    ts_ok = tmp_path / "ts_ok.txt"
    ts_ok.write_text(
        "https://quant-vps.tail12345.ts.net (tailnet only)\n"
        "|-- / proxy http://127.0.0.1:8765\n",
        encoding="utf-8",
    )
    ok_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        loopback_url="http://127.0.0.1:8765",
        tailscale_status_file=ts_ok,
        ntfy_health_url="https://ntfy.tail12345.ts.net/ntfy-health",
        fetcher=_make_fake_fetcher(),
    )
    assert ok_res["ok"] is True
    assert ok_res["exit_code"] == preflight_vps_deploy.EXIT_OK

    # Missing token -> EXIT_CONFIG_ERROR (2)
    cfg_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        None,
        skip_tailscale=True,
        fetcher=_make_fake_fetcher(),
    )
    assert cfg_res["exit_code"] == preflight_vps_deploy.EXIT_CONFIG_ERROR

    # Health contract mismatch -> EXIT_HEALTH_FAILED (3)
    h_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        skip_tailscale=True,
        fetcher=_make_fake_fetcher(
            {
                "https://quant-vps.tail12345.ts.net/v1/health": (
                    200,
                    json.dumps({"liveness": "OK", "auth_mode": "NONE", "trade_mode": "SIMULATION"}).encode(),
                )
            }
        ),
    )
    assert h_res["exit_code"] == preflight_vps_deploy.EXIT_HEALTH_FAILED

    # Forged proxy header returning 200 -> EXIT_AUTH_NEGATIVE_FAILED (4)
    neg_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        loopback_url="http://127.0.0.1:8765",
        skip_tailscale=True,
        fetcher=_make_fake_fetcher({"forged": (200, b'{"ok":true}')}),
    )
    assert neg_res["exit_code"] == preflight_vps_deploy.EXIT_AUTH_NEGATIVE_FAILED

    # Unauthenticated /v1/events returning 200 -> EXIT_AUTH_NEGATIVE_FAILED (4)
    sse_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        skip_tailscale=True,
        fetcher=_make_fake_fetcher({"https://quant-vps.tail12345.ts.net/v1/events": (200, b"")}),
    )
    assert sse_res["exit_code"] == preflight_vps_deploy.EXIT_AUTH_NEGATIVE_FAILED

    # Positive auth returning 401 -> EXIT_AUTH_POSITIVE_FAILED (5)
    pos_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "wrong-token",
        skip_tailscale=True,
        fetcher=_make_fake_fetcher(),
    )
    assert pos_res["exit_code"] == preflight_vps_deploy.EXIT_AUTH_POSITIVE_FAILED

    # Funnel enabled -> EXIT_TAILSCALE_FAILED (6)
    ts_funnel = tmp_path / "ts_funnel.txt"
    ts_funnel.write_text(
        "https://quant-vps.tail12345.ts.net (Funnel on)\n"
        "|-- / proxy http://127.0.0.1:8765\n",
        encoding="utf-8",
    )
    fun_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        tailscale_status_file=ts_funnel,
        fetcher=_make_fake_fetcher(),
    )
    assert fun_res["exit_code"] == preflight_vps_deploy.EXIT_TAILSCALE_FAILED

    # ntfy unhealthy -> EXIT_NTFY_FAILED (7)
    ntfy_res = preflight_vps_deploy.run_preflight(
        "https://quant-vps.tail12345.ts.net",
        "valid-test-token",
        tailscale_status_file=ts_ok,
        ntfy_health_url="https://ntfy.tail12345.ts.net/ntfy-health",
        fetcher=_make_fake_fetcher(
            {
                "https://ntfy.tail12345.ts.net/ntfy-health": (
                    200,
                    json.dumps({"healthy": False}).encode(),
                )
            }
        ),
    )
    assert ntfy_res["exit_code"] == preflight_vps_deploy.EXIT_NTFY_FAILED


def test_qualify_android_t1_t6_readonly_and_t6_negative_control(tmp_path: Path) -> None:
    db_pass = tmp_path / "terminal_pass.sqlite"
    manifest = _seed_terminal_db(db_pass)
    before_sha = hashlib.sha256(db_pass.read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    out_dir = tmp_path / "out_pass"

    rc = qualify_android_t1_t6.main(
        ["--db", str(db_pass), "--manifest", str(manifest_path), "--output-dir", str(out_dir)]
    )
    assert rc == 0
    assert hashlib.sha256(db_pass.read_bytes()).hexdigest() == before_sha

    receipt_path = out_dir / "T1_T6_QUALIFICATION_RECEIPT.json"
    sums_path = out_dir / "SHA256SUMS"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["overall_status"] == "PASS"
    assert receipt["all_passed"] is True
    assert receipt["sqlite_readonly_verified"] is True
    expected_digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    assert sums_path.read_text(encoding="utf-8").strip() == (
        f"{expected_digest}  T1_T6_QUALIFICATION_RECEIPT.json"
    )

    # Confirm helper enforces SQLite read-only / query_only=ON
    conn = qualify_android_t1_t6._open_strict_readonly_sqlite(db_pass)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM notifications")
    finally:
        conn.close()

    # T1 missing HUMAN_ACTION -> FAIL
    db_no_hum = tmp_path / "terminal_no_hum.sqlite"
    _seed_terminal_db(db_no_hum, t1_include_human=False)
    res_no_hum = qualify_android_t1_t6.qualify_android_t1_t6(db_no_hum, manifest)
    assert res_no_hum["all_passed"] is False
    assert "MISSING_RECEIPT_STATE:HUMAN_ACTION" in res_no_hum["cases"]["T1"]["notifications"][0]["errors"]

    # T2 missing DEVICE_RECEIPT -> FAIL
    db_no_dev = tmp_path / "terminal_no_dev.sqlite"
    _seed_terminal_db(db_no_dev, t2_include_device=False)
    res_no_dev = qualify_android_t1_t6.qualify_android_t1_t6(db_no_dev, manifest)
    assert res_no_dev["all_passed"] is False
    assert "MISSING_RECEIPT_STATE:DEVICE_RECEIPT" in res_no_dev["cases"]["T2"]["notifications"][0]["errors"]

    # T3 non-monotonic timestamps -> FAIL
    db_mono = tmp_path / "terminal_mono.sqlite"
    _seed_terminal_db(db_mono, t3_non_monotonic=True)
    res_mono = qualify_android_t1_t6.qualify_android_t1_t6(db_mono, manifest)
    assert res_mono["all_passed"] is False
    assert any(
        err.startswith("NON_MONOTONIC_TIMESTAMPS")
        for err in res_mono["cases"]["T3"]["notifications"][0]["errors"]
    )

    # T6 fabricated DEVICE_RECEIPT -> HARD FAIL
    db_t6 = tmp_path / "terminal_t6_forged.sqlite"
    _seed_terminal_db(db_t6, t6_fabricate_device=True)
    out_fail = tmp_path / "out_fail"
    rc_fail = qualify_android_t1_t6.main(
        ["--db", str(db_t6), "--manifest", str(manifest_path), "--output-dir", str(out_fail)]
    )
    assert rc_fail == 1
    fail_receipt = json.loads(
        (out_fail / "T1_T6_QUALIFICATION_RECEIPT.json").read_text(encoding="utf-8")
    )
    assert fail_receipt["overall_status"] == "FAIL"
    assert "FABRICATED_DEVICE_RECEIPT_ON_T6" in fail_receipt["cases"]["T6"]["notifications"][0]["errors"]

    # Missing manifest case -> exit 2
    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text(json.dumps({"cases": {"T1": manifest["cases"]["T1"]}}), encoding="utf-8")
    rc_cfg = qualify_android_t1_t6.main(
        ["--db", str(db_pass), "--manifest", str(bad_manifest), "--output-dir", str(out_fail)]
    )
    assert rc_cfg == 2


def test_verify_android_build_env_static_only() -> None:
    script = REPO_ROOT / "apps" / "terminal" / "scripts" / "verify_android_build_env.sh"
    proc = subprocess.run(
        ["bash", str(script), "--static-only"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "FIREBASE_COUNT=0" in proc.stdout
    assert "GMS_COUNT=0" in proc.stdout


def test_harden_r1_n_infra_02_preflight_fetch_blocks_redirects_and_oversized_body() -> None:
    import http.server
    import threading

    seen_paths: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_paths.append(self.path)
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/secret-target")
                self.end_headers()
            elif self.path == "/huge":
                payload = b"x" * (preflight_vps_deploy.MAX_PREFLIGHT_BODY_BYTES + 128)
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/ok":
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            return

    host = "127.0.0.1"
    server = http.server.ThreadingHTTPServer((host, 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://{host}:{port}"
        with pytest.raises(RuntimeError, match="REDIRECTS_FORBIDDEN:HTTP_302"):
            preflight_vps_deploy._default_http_fetch(
                f"{base}/redir", {"Authorization": "Bearer secret"}, 5.0
            )
        assert "/secret-target" not in seen_paths

        with pytest.raises(RuntimeError, match="RESPONSE_BODY_TOO_LARGE"):
            preflight_vps_deploy._default_http_fetch(f"{base}/huge", {}, 5.0)

        status, body = preflight_vps_deploy._default_http_fetch(f"{base}/ok", {}, 5.0)
        assert status == 200 and body == b'{"ok":true}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

