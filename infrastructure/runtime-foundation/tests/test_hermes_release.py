"""Offline end-to-end tests for unified one-click Hermes deploy, upgrade, and rollback."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

RUNTIME_FOUNDATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = RUNTIME_FOUNDATION_DIR.parents[1]
if str(RUNTIME_FOUNDATION_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_FOUNDATION_DIR))

from hermes_compatibility import (
    CompatibilityError,
    apply_feishu_overlay,
    check_systemd_timeout,
    load_source_pins,
)
from hermes_release import ReleaseError, run_deploy_or_upgrade, run_rollback, run_status
from hermes_release import main as release_main

PINS_PATH = REPO_ROOT / "infrastructure/feishu-relay/patches/hermes-olympus-source-pins.json"


def _write_runtime_config(tmp_path: Path) -> Path:
    cfg = {
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": "linux_standard",
        "environment": "test",
        "paths": {"root": str(tmp_path)},
        "credentials_mode": "systemd_load_credential",
        "hermes": {},
    }
    cfg_path = tmp_path / "runtime.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def test_systemd_timeout_respects_dropin_override(tmp_path):
    base = tmp_path / "hermes-gateway.service"
    dropin = tmp_path / "stop-timeout.conf"
    base.write_text("[Service]\nTimeoutStopSec=90s\n", encoding="utf-8")
    with pytest.raises(CompatibilityError, match="below required 210s"):
        check_systemd_timeout([base], min_seconds=210)

    dropin.write_text("[Service]\nTimeoutStopSec=4min\n", encoding="utf-8")
    res = check_systemd_timeout([base, dropin], min_seconds=210)
    assert res["status"] == "PASS"
    assert res["effective_seconds"] == 240


def test_feishu_overlay_refuses_unpinned_adapter(tmp_path):
    pins = load_source_pins(PINS_PATH)
    plugin_dir = tmp_path / "feishu"
    plugin_dir.mkdir()
    (plugin_dir / "adapter.py").write_text("# unexpected content\n", encoding="utf-8")
    with pytest.raises(CompatibilityError, match="unexpected Feishu adapter.py SHA256"):
        apply_feishu_overlay(
            plugin_dir,
            patch_path=REPO_ROOT / "infrastructure/feishu-relay/patches/hermes-olympus-feishu-callback.patch",
            ipc_path=REPO_ROOT / "packages/quant_agent_bridge/src/quant_agent_bridge/feishu_unified_ipc.py",
            pins=pins,
        )


def test_one_click_deploy_upgrade_rollback_and_auto_rollback_on_health_failure(tmp_path):
    cfg_path = _write_runtime_config(tmp_path)
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text("[Service]\nTimeoutStopSec=240s\n", encoding="utf-8")

    src_v1 = tmp_path / "src-v1"
    src_v1.mkdir()
    (src_v1 / "VERSION").write_text("1.0.0-olympus\n", encoding="utf-8")

    src_v2 = tmp_path / "src-v2"
    src_v2.mkdir()
    (src_v2 / "VERSION").write_text("1.1.0-next\n", encoding="utf-8")

    # 1. Dry-run mutates nothing
    rc = release_main([
        "deploy", "--config", str(cfg_path), "--pins", str(PINS_PATH),
        "--repo-root", str(REPO_ROOT), "--source-dir", str(src_v1),
        "--release-id", "hermes-agent-1.0.0", "--unit-file", str(unit),
        "--skip-overlay", "--dry-run",
    ])
    assert rc == 0
    install_link = tmp_path / "usr/local/lib/hermes-agent"
    assert not install_link.exists()

    # 2. Deploy v1 -> version-independent symlink points to v1
    res1 = run_deploy_or_upgrade(
        mode="deploy",
        config_path=cfg_path,
        pins_path=PINS_PATH,
        repo_root=REPO_ROOT,
        source_dir=src_v1,
        release_id="hermes-agent-1.0.0",
        backup_dir=None,
        unit_files=[unit],
        health_cmd="true",
        skip_backup=False,
        skip_overlay=True,
        dry_run=False,
    )
    assert res1["status"] == "PASS"
    assert install_link.is_symlink()
    assert (install_link / "VERSION").read_text(encoding="utf-8") == "1.0.0-olympus\n"

    # Seed persistent SQLite data inside version-independent home
    home_dir = tmp_path / "var/lib/hermes"
    with sqlite3.connect(str(home_dir / "state.db")) as conn:
        conn.execute("CREATE TABLE notes (x TEXT)")
        conn.execute("INSERT INTO notes VALUES (?)", ("persist-across-upgrade",))
        conn.commit()

    # 3. Failed health check on upgrade auto-rolls back symlink to v1
    with pytest.raises(ReleaseError, match="auto-rolled back"):
        run_deploy_or_upgrade(
            mode="upgrade",
            config_path=cfg_path,
            pins_path=PINS_PATH,
            repo_root=REPO_ROOT,
            source_dir=src_v2,
            release_id="hermes-agent-1.1.0-bad",
            backup_dir=tmp_path / "backup-bad",
            unit_files=[unit],
            health_cmd="false",
            skip_backup=False,
            skip_overlay=True,
            dry_run=False,
        )
    assert (install_link / "VERSION").read_text(encoding="utf-8") == "1.0.0-olympus\n"

    # 4. Successful upgrade to v2 takes backup, keeps home data intact, switches symlink
    res2 = run_deploy_or_upgrade(
        mode="upgrade",
        config_path=cfg_path,
        pins_path=PINS_PATH,
        repo_root=REPO_ROOT,
        source_dir=src_v2,
        release_id="hermes-agent-1.1.0",
        backup_dir=tmp_path / "backup-v2",
        unit_files=[unit],
        health_cmd="true",
        skip_backup=False,
        skip_overlay=True,
        dry_run=False,
    )
    assert res2["status"] == "PASS"
    assert res2["backup_manifest"]["sqlite_databases"] == 1
    assert (install_link / "VERSION").read_text(encoding="utf-8") == "1.1.0-next\n"
    with sqlite3.connect(str(home_dir / "state.db")) as conn:
        assert conn.execute("SELECT x FROM notes").fetchone() == ("persist-across-upgrade",)

    # 5. Manual rollback atomically restores v1
    rb = run_rollback(config_path=cfg_path)
    assert rb["status"] == "PASS"
    assert (install_link / "VERSION").read_text(encoding="utf-8") == "1.0.0-olympus\n"
    st = run_status(config_path=cfg_path)
    assert st["active_target"].endswith("hermes-agent-1.0.0")
