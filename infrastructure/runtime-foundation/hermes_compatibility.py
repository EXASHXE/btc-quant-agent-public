"""Hermes v1.0.0 Olympus source-pin verification, Feishu overlay applier, and systemd checks."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

PINS_SCHEMA = "QUANT_HERMES_OLYMPUS_SOURCE_PINS_V1"
_TIMEOUT_RE = re.compile(r"^\s*TimeoutStopSec\s*=\s*(.+?)\s*$")


class CompatibilityError(ValueError):
    """Raised when Hermes compatibility pins, overlay, or systemd checks fail."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_source_pins(pins_path: Path) -> dict[str, object]:
    if not pins_path.is_file():
        raise CompatibilityError(f"missing source pins file: {pins_path}")
    pins = json.loads(pins_path.read_text(encoding="utf-8"))
    if pins.get("schema") != PINS_SCHEMA:
        raise CompatibilityError("unsupported Hermes source pins schema")
    return pins


def verify_repo_overlay_assets(
    pins_path: Path, *, patches_dir: Path, repo_root: Path
) -> dict[str, object]:
    pins = load_source_pins(pins_path)
    feishu = pins["feishu_plugin"]
    patch_path = patches_dir / str(feishu["patch"])
    ipc_path = repo_root / str(feishu["ipc_module"])
    if not patch_path.is_file():
        raise CompatibilityError(f"missing Feishu overlay patch: {patch_path}")
    if not ipc_path.is_file():
        raise CompatibilityError(f"missing canonical IPC module: {ipc_path}")
    actual_patch_sha = sha256_file(patch_path)
    actual_ipc_sha = sha256_file(ipc_path)
    if actual_patch_sha != feishu["patch_sha256"]:
        raise CompatibilityError("Feishu overlay patch SHA256 mismatch")
    if actual_ipc_sha != feishu["ipc_module_sha256"]:
        raise CompatibilityError("canonical feishu_unified_ipc.py SHA256 mismatch")
    return {
        "hermes_commit": pins["hermes_commit"],
        "patch_path": str(patch_path),
        "patch_sha256": actual_patch_sha,
        "ipc_path": str(ipc_path),
        "ipc_sha256": actual_ipc_sha,
    }


def apply_feishu_overlay(
    plugin_dir: Path,
    *,
    patch_path: Path,
    ipc_path: Path,
    pins: dict[str, object],
    dry_run: bool = False,
) -> dict[str, object]:
    """Idempotently apply and SHA256-verify the Feishu callback overlay."""
    feishu = pins["feishu_plugin"]
    adapter_path = plugin_dir / str(feishu["file"])
    if not adapter_path.is_file():
        raise CompatibilityError(f"missing Feishu plugin adapter: {adapter_path}")

    current_sha = sha256_file(adapter_path)
    expected_base = str(feishu["base_adapter_sha256"])
    expected_patched = str(feishu["patched_adapter_sha256"])
    expected_ipc = str(feishu["ipc_module_sha256"])

    if current_sha == expected_patched:
        action = "ALREADY_PATCHED"
    elif current_sha == expected_base:
        action = "PATCH_APPLIED"
    else:
        raise CompatibilityError(
            f"unexpected Feishu adapter.py SHA256 {current_sha}; refusing unpinned patch"
        )

    dest_ipc = plugin_dir / "feishu_unified_ipc.py"
    if dry_run:
        return {
            "status": "DRY_RUN",
            "action": action,
            "adapter_path": str(adapter_path),
            "ipc_dest": str(dest_ipc),
        }

    if action == "PATCH_APPLIED":
        proc = subprocess.run(
            ["patch", "--batch", "--forward", "-p1", "-i", str(patch_path)],
            cwd=str(plugin_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise CompatibilityError(f"patch failed ({proc.returncode}): {proc.stderr.strip()}")
        post_sha = sha256_file(adapter_path)
        if post_sha != expected_patched:
            raise CompatibilityError(
                f"patched adapter.py SHA256 mismatch: {post_sha} != {expected_patched}"
            )

    shutil.copyfile(ipc_path, dest_ipc)
    if sha256_file(dest_ipc) != expected_ipc:
        raise CompatibilityError("copied feishu_unified_ipc.py SHA256 mismatch")

    return {
        "status": "PASS",
        "action": action,
        "adapter_sha256": sha256_file(adapter_path),
        "ipc_sha256": sha256_file(dest_ipc),
    }


def parse_systemd_duration_seconds(raw: str) -> int:
    text = raw.strip().lower()
    if text == "infinity":
        return 10**9
    if text.isdigit():
        return int(text)
    total = 0
    matched = False
    for amount, unit in re.findall(r"(\d+)\s*(min|m|sec|s|h)", text):
        matched = True
        val = int(amount)
        if unit in ("min", "m"):
            total += val * 60
        elif unit == "h":
            total += val * 3600
        else:
            total += val
    if not matched:
        raise CompatibilityError(f"unrecognized systemd duration: {raw!r}")
    return total


def check_systemd_timeout(unit_files: list[Path], *, min_seconds: int = 210) -> dict[str, object]:
    """Resolve effective TimeoutStopSec across base unit and drop-ins."""
    effective: int | None = None
    source: str | None = None
    for path in unit_files:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _TIMEOUT_RE.match(line)
            if match:
                effective = parse_systemd_duration_seconds(match.group(1))
                source = str(path)
    if effective is None:
        raise CompatibilityError("TimeoutStopSec not found in supplied unit files")
    if effective < min_seconds:
        raise CompatibilityError(
            f"effective TimeoutStopSec={effective}s is below required {min_seconds}s"
        )
    return {"status": "PASS", "effective_seconds": effective, "source": source}
