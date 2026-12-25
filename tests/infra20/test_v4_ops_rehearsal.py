"""Offline verification tests for V4-B3 ops rehearsal kit."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_DIR = REPO_ROOT / "infrastructure" / "infra20"
S2_SCRIPT = INFRA_DIR / "rehearse_s2_clean_cache_upgrade.py"
VPS_SCRIPT = INFRA_DIR / "rehearse_vps_restore.py"
HEARTBEAT_SCRIPT = INFRA_DIR / "quant_external_heartbeat.py"


def _run_cli(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_infra20_rehearsal_and_heartbeat_scripts_are_0755() -> None:
    for script in (HEARTBEAT_SCRIPT, S2_SCRIPT, VPS_SCRIPT):
        assert script.is_file(), f"Missing script: {script}"
        mode = stat.S_IMODE(script.stat().st_mode)
        assert mode == 0o755, f"Expected 0755 on {script.name}, got {oct(mode)}"


def test_s2_clean_cache_upgrade_rehearsal_pass_and_legacy_leak_fail(tmp_path: Path) -> None:
    work_dir = tmp_path / "s2_work"
    receipt_path = tmp_path / "s2_receipt.json"
    proc = _run_cli(S2_SCRIPT, "--work-dir", str(work_dir), "--output", str(receipt_path))
    assert proc.returncode == 0, proc.stderr or proc.stdout

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["ok"] is True
    assert receipt["exit_code"] == 0
    assert receipt["production_paths_mutated"] is False
    assert receipt["phase1_legacy_seed"]["legacy_points_seeded"] == 9
    assert receipt["phase1_legacy_seed"]["legacy_points_retained_on_load"] == 0
    assert receipt["phase2_mock_503_refresh"]["persisted_point_count"] == 0
    assert receipt["phase2_mock_503_refresh"]["freshness_status"] == "UNAVAILABLE"
    assert receipt["phase2_mock_503_refresh"]["binary_float_count"] == 0
    assert receipt["phase3_verified_post_close_refresh"]["freshness_status"] == "AVAILABLE"
    assert receipt["phase3_verified_post_close_refresh"]["timestamp_invariant_ok"] is True
    assert receipt["phase3_verified_post_close_refresh"]["dropped_unclosed_count"] > 0
    assert receipt["phase3_verified_post_close_refresh"]["binary_float_count"] == 0

    # Auditing the recovered clean cache must pass.
    clean_cache = work_dir / "exogenous" / "s2_cache.json"
    audit_ok = _run_cli(S2_SCRIPT, "--audit-cache", str(clean_cache), "--require-nonempty")
    assert audit_ok.returncode == 0, audit_ok.stderr or audit_ok.stdout

    # Inject a legacy point lacking fetched_ms -> audit MUST fail non-zero.
    tampered = json.loads(clean_cache.read_text(encoding="utf-8"))
    del tampered["series"]["spy"][0]["fetched_ms"]
    leaked_cache = tmp_path / "leaked_cache.json"
    leaked_cache.write_text(json.dumps(tampered), encoding="utf-8")
    audit_leak = _run_cli(S2_SCRIPT, "--audit-cache", str(leaked_cache))
    assert audit_leak.returncode == 1
    leak_receipt = json.loads(audit_leak.stdout)
    assert leak_receipt["ok"] is False
    assert any("MISSING_OR_INVALID_FETCHED_MS:spy" in e for e in leak_receipt["errors"])

    # Inject bad timestamp ordering (fetched_ms < available_ms) -> audit MUST fail non-zero.
    bad_ts = json.loads(clean_cache.read_text(encoding="utf-8"))
    bad_ts["series"]["qqq"][0]["fetched_ms"] = bad_ts["series"]["qqq"][0]["available_ms"] - 1
    bad_ts_cache = tmp_path / "bad_ts_cache.json"
    bad_ts_cache.write_text(json.dumps(bad_ts), encoding="utf-8")
    audit_ts = _run_cli(S2_SCRIPT, "--audit-cache", str(bad_ts_cache))
    assert audit_ts.returncode == 1
    ts_receipt = json.loads(audit_ts.stdout)
    assert any("TIMESTAMP_INVARIANT_VIOLATION:qqq" in e for e in ts_receipt["errors"])


def test_vps_restore_rehearsal_pass_and_injected_failures(tmp_path: Path) -> None:
    receipt_path = tmp_path / "vps_receipt.json"
    proc = _run_cli(VPS_SCRIPT, "--output", str(receipt_path))
    assert proc.returncode == 0, proc.stderr or proc.stdout

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["ok"] is True
    assert receipt["exit_code"] == 0
    assert receipt["production_paths_mutated"] is False
    assert receipt["systemctl_invoked"] is False
    assert receipt["loopback_service_check"]["bind_host"] == "127.0.0.1"
    assert receipt["loopback_service_check"]["require_auth"] is True
    assert receipt["tailscale_serve_check"]["funnel"] == "OFF"
    assert receipt["executable_scripts_check"]["ok"] is True
    assert receipt["sqlite_3store_roundtrip"]["all_zero_diff"] is True

    for store_name in ("manual_trade_journal", "terminal_app", "trade_execution"):
        info = receipt["sqlite_3store_roundtrip"]["stores"][store_name]
        assert info["ok"] is True
        assert info["zero_diff"] is True
        assert info["backup"]["integrity"] == "ok"
        assert info["backup"]["journal_mode"] == "delete"
        assert info["backup"]["mode"] == "0o600"
        assert info["restore"]["integrity"] == "ok"
        assert info["restore"]["journal_mode"] == "delete"
        assert info["restore"]["mode"] == "0o600"

    # Inject Tailscale Funnel ON -> must exit non-zero.
    funnel_file = tmp_path / "ts_funnel.txt"
    funnel_file.write_text(
        "https://quant-vps.tailnet.ts.net (Funnel on)\n"
        "|-- / proxy http://127.0.0.1:8765\n",
        encoding="utf-8",
    )
    proc_funnel = _run_cli(VPS_SCRIPT, "--tailscale-status-file", str(funnel_file))
    assert proc_funnel.returncode == 1
    assert any("TAILSCALE_STATUS" in e for e in json.loads(proc_funnel.stdout)["errors"])

    # Inject non-loopback 0.0.0.0 & missing --require-auth -> must exit non-zero.
    bad_svc = tmp_path / "bad.service"
    bad_svc.write_text(
        "[Service]\n"
        "ExecStart=/opt/quant/venv/bin/python -m quant_api.app "
        "--host 0.0.0.0 --port 8765 --trade-mode SIMULATION\n",
        encoding="utf-8",
    )
    proc_svc = _run_cli(VPS_SCRIPT, "--service-file", str(bad_svc))
    assert proc_svc.returncode == 1
    svc_errors = json.loads(proc_svc.stdout)["errors"]
    assert any("NON_LOOPBACK_OR_MISSING_HOST" in e for e in svc_errors)
    assert "MISSING_REQUIRE_AUTH_FLAG" in svc_errors

    # Inject corrupted SQLite file -> must exit non-zero.
    bad_state = tmp_path / "corrupt_state"
    for rel in (
        "operator/manual_trade_journal.sqlite",
        "terminal/terminal_app.sqlite",
        "execution/trade_execution.sqlite",
    ):
        db = bad_state / rel
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            conn.commit()
    (bad_state / "terminal/terminal_app.sqlite").write_bytes(b"NOT_A_SQLITE_DATABASE")
    proc_corrupt = _run_cli(VPS_SCRIPT, "--state-root", str(bad_state))
    assert proc_corrupt.returncode == 1
    assert any("terminal_app" in e for e in json.loads(proc_corrupt.stdout)["errors"])

    # Inject non-executable heartbeat script copy -> must exit non-zero.
    bad_infra = tmp_path / "bad_infra"
    bad_infra.mkdir()
    for name in ("quant_external_heartbeat.py", "preflight_vps_deploy.py", "qualify_android_t1_t6.py"):
        dst = bad_infra / name
        shutil.copy2(INFRA_DIR / name, dst)
        os.chmod(dst, 0o644)
    proc_mode = _run_cli(VPS_SCRIPT, "--infra-dir", str(bad_infra))
    assert proc_mode.returncode == 1
    assert any("SCRIPT_MODE_NOT_0755" in e for e in json.loads(proc_mode.stdout)["errors"])
