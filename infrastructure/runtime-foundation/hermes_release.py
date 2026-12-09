"""Unified one-click deploy, upgrade, preflight, status, and rollback CLI for Hermes."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from hermes_compatibility import (
    CompatibilityError,
    apply_feishu_overlay,
    check_systemd_timeout,
    load_source_pins,
    verify_repo_overlay_assets,
)
from hermes_state import create_state_backup, verify_state_backup

from quant_runtime import RuntimeConfig, RuntimePaths

RELEASE_STATE_SCHEMA = "QUANT_HERMES_RELEASE_STATE_V1"


class ReleaseError(RuntimeError):
    """Raised when a release transaction fails."""


def _atomic_symlink_switch(link_path: Path, target: Path) -> Path | None:
    """Atomically switch a version-independent symlink to target via os.replace()."""
    if not target.is_dir():
        raise ReleaseError(f"target release directory does not exist: {target}")
    link_path.parent.mkdir(parents=True, exist_ok=True)
    previous: Path | None = None
    if link_path.is_symlink():
        previous = link_path.resolve()
    elif link_path.exists():
        raise ReleaseError(f"install_root exists and is not a symlink: {link_path}")
    tmp_link = link_path.parent / f".{link_path.name}.next.{os.getpid()}"
    if tmp_link.is_symlink() or tmp_link.exists():
        tmp_link.unlink()
    os.symlink(str(target), str(tmp_link))
    os.replace(str(tmp_link), str(link_path))
    return previous


def _load_paths(config_path: Path) -> RuntimePaths:
    cfg = RuntimeConfig.from_file(config_path)
    paths = RuntimePaths.from_config(cfg)
    if paths.hermes is None:
        raise ReleaseError("runtime configuration must include a hermes block")
    return paths


def _write_state(state_path: Path, doc: dict[str, object]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(str(tmp), str(state_path))


def run_preflight(
    *,
    config_path: Path,
    pins_path: Path,
    repo_root: Path,
    unit_files: list[Path],
) -> dict[str, object]:
    paths = _load_paths(config_path)
    assert paths.hermes is not None
    pins = load_source_pins(pins_path)
    assets = verify_repo_overlay_assets(
        pins_path,
        patches_dir=repo_root / "infrastructure/feishu-relay/patches",
        repo_root=repo_root,
    )
    systemd_res: dict[str, object] = {"status": "SKIPPED"}
    if unit_files:
        min_sec = int(pins.get("systemd_min_timeout_stop_sec", 210))
        systemd_res = check_systemd_timeout(unit_files, min_seconds=min_sec)
    return {
        "status": "PASS",
        "profile": paths.profile,
        "install_root": str(paths.hermes.install_root),
        "releases_dir": str(paths.hermes.releases),
        "home": str(paths.hermes.home),
        "assets": assets,
        "systemd": systemd_res,
    }


def run_deploy_or_upgrade(
    *,
    mode: str,
    config_path: Path,
    pins_path: Path,
    repo_root: Path,
    source_dir: Path,
    release_id: str,
    backup_dir: Path | None,
    unit_files: list[Path],
    health_cmd: str | None,
    skip_backup: bool,
    skip_overlay: bool,
    dry_run: bool,
) -> dict[str, object]:
    preflight = run_preflight(
        config_path=config_path,
        pins_path=pins_path,
        repo_root=repo_root,
        unit_files=unit_files,
    )
    paths = _load_paths(config_path)
    assert paths.hermes is not None
    h = paths.hermes
    pins = load_source_pins(pins_path)

    if not source_dir.is_dir():
        raise ReleaseError(f"source_dir does not exist: {source_dir}")
    staged_target = h.releases / release_id

    if dry_run:
        return {
            "status": "DRY_RUN",
            "mode": mode,
            "release_id": release_id,
            "install_root": str(h.install_root),
            "staged_target": str(staged_target),
            "home": str(h.home),
            "preflight": preflight,
        }

    h.releases.mkdir(parents=True, exist_ok=True)
    h.home.mkdir(parents=True, exist_ok=True)
    h.plugins.mkdir(parents=True, exist_ok=True)

    backup_result: dict[str, object] | None = None
    if not skip_backup and any(h.home.iterdir()):
        chosen_backup = backup_dir or (h.releases / f"backup-{release_id}")
        backup_result = create_state_backup(h.home, chosen_backup)
        verify_state_backup(chosen_backup)

    if not staged_target.exists():
        shutil.copytree(source_dir, staged_target, symlinks=True)

    overlay_result: dict[str, object] = {"status": "SKIPPED"}
    if not skip_overlay:
        overlay_result = apply_feishu_overlay(
            h.feishu_plugin,
            patch_path=repo_root / "infrastructure/feishu-relay/patches" / str(pins["feishu_plugin"]["patch"]),
            ipc_path=repo_root / str(pins["feishu_plugin"]["ipc_module"]),
            pins=pins,
        )

    previous_target = _atomic_symlink_switch(h.install_root, staged_target)

    if health_cmd:
        proc = subprocess.run(health_cmd, shell=True, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            if previous_target is not None and previous_target.is_dir():
                _atomic_symlink_switch(h.install_root, previous_target)
            elif h.install_root.is_symlink():
                h.install_root.unlink()
            raise ReleaseError(
                f"post-switch health check failed ({proc.returncode}); auto-rolled back to {previous_target}"
            )

    state_doc: dict[str, object] = {
        "schema": RELEASE_STATE_SCHEMA,
        "updated_utc": datetime.now(UTC).isoformat(),
        "mode": mode,
        "release_id": release_id,
        "install_root": str(h.install_root),
        "current_target": str(staged_target.resolve()),
        "previous_target": str(previous_target) if previous_target is not None else None,
        "home": str(h.home),
        "backup_manifest": backup_result,
        "overlay": overlay_result,
    }
    _write_state(h.release_state, state_doc)
    return {"status": "PASS", **state_doc}


def run_rollback(*, config_path: Path) -> dict[str, object]:
    paths = _load_paths(config_path)
    assert paths.hermes is not None
    h = paths.hermes
    if not h.release_state.is_file():
        raise ReleaseError(f"missing release state file: {h.release_state}")
    state = json.loads(h.release_state.read_text(encoding="utf-8"))
    previous = state.get("previous_target")
    if not previous:
        raise ReleaseError("no previous_target recorded for rollback")
    prev_path = Path(str(previous))
    current_before = _atomic_symlink_switch(h.install_root, prev_path)
    updated: dict[str, object] = {
        **state,
        "updated_utc": datetime.now(UTC).isoformat(),
        "mode": "rollback",
        "current_target": str(prev_path.resolve()),
        "previous_target": str(current_before) if current_before is not None else None,
    }
    _write_state(h.release_state, updated)
    return {"status": "PASS", **updated}


def run_status(*, config_path: Path) -> dict[str, object]:
    paths = _load_paths(config_path)
    assert paths.hermes is not None
    h = paths.hermes
    target = str(h.install_root.resolve()) if h.install_root.is_symlink() else None
    state = json.loads(h.release_state.read_text(encoding="utf-8")) if h.release_state.is_file() else None
    return {
        "profile": paths.profile,
        "install_root": str(h.install_root),
        "active_target": target,
        "home": str(h.home),
        "release_state": state,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unified QUANT Hermes deploy/upgrade/rollback CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    default_repo = Path(__file__).resolve().parents[2]
    default_pins = default_repo / "infrastructure/feishu-relay/patches/hermes-olympus-source-pins.json"

    for name in ("preflight", "deploy", "upgrade"):
        p = sub.add_parser(name)
        p.add_argument("--config", type=Path, required=True)
        p.add_argument("--pins", type=Path, default=default_pins)
        p.add_argument("--repo-root", type=Path, default=default_repo)
        p.add_argument("--unit-file", type=Path, action="append", default=[])
        if name in ("deploy", "upgrade"):
            p.add_argument("--source-dir", type=Path, required=True)
            p.add_argument("--release-id", required=True)
            p.add_argument("--backup-dir", type=Path, default=None)
            p.add_argument("--health-cmd", default=None)
            p.add_argument("--skip-backup", action="store_true")
            p.add_argument("--skip-overlay", action="store_true")
            p.add_argument("--dry-run", action="store_true")

    for name in ("rollback", "status"):
        p = sub.add_parser(name)
        p.add_argument("--config", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "preflight":
            out = run_preflight(
                config_path=args.config,
                pins_path=args.pins,
                repo_root=args.repo_root,
                unit_files=args.unit_file,
            )
        elif args.cmd in ("deploy", "upgrade"):
            out = run_deploy_or_upgrade(
                mode=args.cmd,
                config_path=args.config,
                pins_path=args.pins,
                repo_root=args.repo_root,
                source_dir=args.source_dir,
                release_id=args.release_id,
                backup_dir=args.backup_dir,
                unit_files=args.unit_file,
                health_cmd=args.health_cmd,
                skip_backup=args.skip_backup,
                skip_overlay=args.skip_overlay,
                dry_run=args.dry_run,
            )
        elif args.cmd == "rollback":
            out = run_rollback(config_path=args.config)
        else:
            out = run_status(config_path=args.config)
    except (CompatibilityError, ReleaseError, ValueError, OSError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
