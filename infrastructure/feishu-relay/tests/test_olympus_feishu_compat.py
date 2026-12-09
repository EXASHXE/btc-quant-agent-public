"""Offline compatibility verification for Hermes v1.0.0 Olympus Feishu 2.0.0 overlay pins."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PATCHES_DIR = REPO_ROOT / "infrastructure/feishu-relay/patches"
PINS_PATH = PATCHES_DIR / "hermes-olympus-source-pins.json"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_olympus_source_pins_and_overlay_hashes_match_repo():
    pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    assert pins["schema"] == "QUANT_HERMES_OLYMPUS_SOURCE_PINS_V1"
    assert pins["hermes_commit"] == "2e0157dd930767521e3f9ed1a7f61a7b59a0576d"
    assert pins["systemd_min_timeout_stop_sec"] == 210

    feishu = pins["feishu_plugin"]
    patch_file = PATCHES_DIR / feishu["patch"]
    ipc_file = REPO_ROOT / feishu["ipc_module"]
    assert patch_file.is_file()
    assert ipc_file.is_file()
    assert _sha256(patch_file) == feishu["patch_sha256"]
    assert _sha256(ipc_file) == feishu["ipc_module_sha256"]

    sdk_patch = PATCHES_DIR / pins["sdk"]["patch"]
    assert sdk_patch.is_file()


def test_olympus_feishu_overlay_patch_preserves_reserved_callback_interception():
    patch_text = (PATCHES_DIR / "hermes-olympus-feishu-callback.patch").read_text(encoding="utf-8")
    assert "+from .feishu_unified_ipc import forward_card_action, is_quant_action" in patch_text
    assert "+        if is_quant_action(action):" in patch_text
    assert "+            return forward_card_action(" in patch_text
    assert "response_type=P2CardActionTriggerResponse" in patch_text
    assert "self._loop_accepts_callbacks(loop)" in patch_text
