#!/usr/bin/env python3
"""Verify pinned inputs and stage isolated patched source copies for offline tests."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

RELAY = Path(__file__).resolve().parent
HELPER = (
    RELAY.parents[1] / "packages/quant_agent_bridge/src/quant_agent_bridge/feishu_unified_ipc.py"
)
PINS = json.loads((RELAY / "patches/unified-source-pins.json").read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(*args, cwd):
    completed = subprocess.run(args, check=True, cwd=cwd, capture_output=True, text=True)
    print(f"exit=0 cwd={cwd} {' '.join(args)}", flush=True)
    return completed.stdout.strip()


def verify(source, pins):
    for relative, expected in pins["source_sha256"].items():
        if sha(source / relative) != expected:
            raise ValueError(f"Source pin mismatch for {relative}")
        print(f"sha256 {expected} {relative}")


def stage(hermes, sdk, destination):
    if run("git", "rev-parse", "HEAD", cwd=hermes) != PINS["hermes_commit"]:
        raise ValueError("Hermes commit mismatch")
    if run("git", "status", "--porcelain", cwd=hermes):
        raise ValueError("Hermes worktree is dirty")
    metadata = sdk / f"lark_oapi-{PINS['lark_oapi_version']}.dist-info/METADATA"
    if f"Version: {PINS['lark_oapi_version']}" not in metadata.read_text().splitlines():
        raise ValueError("SDK version mismatch")
    verify(hermes, PINS["hermes"])
    verify(sdk, PINS["sdk"])
    destination.mkdir(mode=0o700)
    ignore = shutil.ignore_patterns("__pycache__")
    hermes_copy = destination / "hermes"
    sdk_copy = destination / "sdk"
    shutil.copytree(hermes / "plugins/platforms/feishu", hermes_copy / "plugins/platforms/feishu",
                    ignore=ignore)
    shutil.copy2(hermes / "plugins/__init__.py", hermes_copy / "plugins/__init__.py")
    shutil.copytree(sdk / "lark_oapi", sdk_copy / "lark_oapi", ignore=ignore)
    shutil.copy2(HELPER, (hermes_copy / PINS["hermes"]["file"]).with_name(HELPER.name))
    for label, copy in (("hermes", hermes_copy), ("sdk", sdk_copy)):
        pins = PINS[label]
        patch = str(RELAY / "patches" / pins["patch"])
        source = copy / pins["file"]
        run("git", "apply", "--check", patch, cwd=copy)
        run("git", "apply", patch, cwd=copy)
        if sha(source) != pins["patched_sha256"]:
            raise ValueError(f"Patched {label} hash mismatch")
        run("git", "apply", "--reverse", "--check", patch, cwd=copy)
        run("git", "apply", "--reverse", patch, cwd=copy)
        if sha(source) != pins["source_sha256"][pins["file"]]:
            raise ValueError(f"Reverted {label} hash mismatch")
        run("git", "apply", patch, cwd=copy)
        print(f"verified patched {label} sha256={sha(source)}")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    for name in ("hermes", "sdk", "destination"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    stage(args.hermes.resolve(), args.sdk.resolve(), args.destination.resolve())


if __name__ == "__main__":
    main()
