from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from quant_runtime import RuntimeConfig, RuntimePaths


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_run_radar_resolves_defaults_from_runtime_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "runtime.json"
    cfg_file.write_text(
        json.dumps(
            {
                "schema": "QUANT_RUNTIME_CONFIG_V1",
                "profile": "legacy",
                "environment": "production",
                "credentials_mode": "systemd_load_credential",
                "paths": {
                    "app": str(tmp_path / "app"),
                    "config": str(tmp_path / "cfg"),
                    "operator": str(tmp_path / "op"),
                    "radar": str(tmp_path / "radar"),
                    "workspace": str(tmp_path / "ws"),
                    "delivery": str(tmp_path / "ws"),
                    "cache": str(tmp_path / "radar" / "radar-v2" / "live_public"),
                    "logs": str(tmp_path / "logs"),
                    "run": str(tmp_path / "run"),
                    "python_env": str(tmp_path / "venv"),
                    "public_history": str(tmp_path / "ws" / "public_history_4h.json"),
                },
            }
        ),
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[3]
    mod = _load_module("test_run_radar_mod", repo_root / "infrastructure/s6-radar/run_radar.py")
    approval, config, bin_dir, state = mod._resolve_runtime_defaults(str(cfg_file))
    assert approval == tmp_path / "cfg" / "owner-approved"
    assert config == tmp_path / "op" / "config.json"
    assert bin_dir == tmp_path / "venv" / "bin"
    assert state == str(tmp_path / "op")


def test_production_gateway_resolves_paths_from_runtime_paths(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    relay_dir = str(repo_root / "infrastructure/feishu-relay")
    if relay_dir not in sys.path:
        sys.path.insert(0, relay_dir)
    from run_feishu_production_gateway import build_production_gateway

    from quant_transport.clock import SystemClock

    op = tmp_path / "op"
    radar = tmp_path / "radar"
    ws = tmp_path / "ws"
    cfg_dir = tmp_path / "cfg"
    creds = tmp_path / "creds"
    for d in (op, radar, ws, cfg_dir, creds):
        d.mkdir(mode=0o700)
    (op / "decision.sqlite").write_bytes(b"")
    pairing = cfg_dir / "paired-owner.json"
    pairing.write_text(json.dumps({"ou_testowner123456": {"role": "OWNER"}}), encoding="utf-8")
    pairing.chmod(0o600)
    config_path = cfg_dir / "ingress.json"
    config_raw = b"{}"
    config_path.write_bytes(config_raw)
    config_path.chmod(0o600)
    (creds / "quant-feishu-gateway-key").write_bytes(b"g" * 32)
    (creds / "quant-feishu-gateway-key").chmod(0o400)
    (creds / "quant-feishu-action-key").write_bytes(b"a" * 32)
    (creds / "quant-feishu-action-key").chmod(0o400)

    rp = RuntimePaths.from_config(
        RuntimeConfig.from_mapping(
            {
                "schema": "QUANT_RUNTIME_CONFIG_V1",
                "profile": "legacy",
                "environment": "production",
                "credentials_mode": "systemd_load_credential",
                "paths": {
                    "app": str(tmp_path / "app"),
                    "config": str(cfg_dir),
                    "operator": str(op),
                    "radar": str(radar),
                    "workspace": str(ws),
                    "delivery": str(ws),
                    "cache": str(radar / "radar-v2" / "live_public"),
                    "logs": str(tmp_path / "logs"),
                    "run": str(tmp_path / "run"),
                    "python_env": str(tmp_path / "venv"),
                    "public_history": str(ws / "public_history_4h.json"),
                },
            }
        )
    )
    env = {
        "enabled": True,
        "pairing_policy": str(pairing),
        "home_chat_id": "oc_testchat123",
        "recipient_open_id": "ou_testowner123456",
        "layer2": {"enabled": False},
    }
    gateway, _ = build_production_gateway(
        env,
        credentials_dir=creds,
        clock=SystemClock(),
        config_path=config_path,
        config_raw=config_raw,
        app_id="cli_testapp123",
        runtime_paths=rp,
    )
    assert (ws / "public_history_4h.json") in gateway.interaction.facade.__dict__.values()


def test_core_and_bridge_cli_default_to_configured_operator(tmp_path, monkeypatch):
    from quant_agent_bridge.cli import state_path as bridge_state_path
    from quant_core.cli import state_path

    cfg = tmp_path / "runtime.json"
    cfg.write_text(json.dumps({
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": "linux_standard",
        "environment": "production",
        "paths": {"root": str(tmp_path)},
        "credentials_mode": "systemd_load_credential",
    }))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(cfg))
    assert state_path() == tmp_path / "var/lib/quant/operator"
    assert bridge_state_path() == state_path()
    assert state_path(str(tmp_path / "offline")) == tmp_path / "offline"


def test_single_head_bundle_build_and_verification(tmp_path, monkeypatch):
    import ast
    import hashlib
    import io
    import os
    import runpy
    import tarfile

    repo = Path(__file__).resolve().parents[3]
    foundation = repo / "infrastructure/runtime-foundation"
    builder = _load_module("test_single_head_builder", foundation / "build_live_bundle.py")
    preflight = _load_module("test_single_head_preflight", repo / "infrastructure/s6-radar/preflight_radar.py")
    quantctl = _load_module("test_single_head_quantctl", foundation / "quantctl.py")

    # Provide a deterministic local archive for the build while the candidate is being edited.
    files = io.BytesIO()
    with tarfile.open(fileobj=files, mode="w") as archive:
        paths = [builder.PLUGIN, "scripts/qa/generate_release_manifest.py"]
        paths.extend(f"{builder.S6}/{name}.py" for name in builder.RADAR_SCRIPTS)
        paths.extend(f"{builder.APP}/systemd/standard/{name}" for name in quantctl.UNITS)
        paths.extend(f"{builder.RELAY}/{name}" for name in ("run_feishu_unified_ingress.py", "sandbox_canary.py"))
        for name in builder.PACKAGES:
            root = repo / "packages" / name
            paths.append((root / "pyproject.toml").relative_to(repo).as_posix())
            paths.extend(path.relative_to(repo).as_posix() for path in (root / "src").rglob("*")
                         if path.is_file() and "__pycache__" not in path.parts)
        for path in paths:
            archive.add(repo / path, arcname=path, recursive=False)
    head, tree = "a" * 40, "b" * 40
    git_operations = []

    def git(*args):
        git_operations.append(args)
        match args[:2]:
            case ("archive", "HEAD"):
                return files.getvalue()
            case ("rev-parse", "HEAD"):
                return f"{head}\n".encode()
            case ("rev-parse", "HEAD^{tree}"):
                return f"{tree}\n".encode()
            case ("bundle", "create"):
                assert args[3:] == ("HEAD",)
                Path(args[2]).write_text(head)
                return b""
            case ("bundle", "list-heads"):
                return f"{head} HEAD\n".encode()
            case _:
                raise AssertionError(args)

    monkeypatch.setattr(builder, "git", git)
    bundle = tmp_path / "bundle"
    builder.build(bundle, head, Path(sys.executable))
    assert [item[:2] for item in git_operations] == [
        ("rev-parse", "HEAD"), ("rev-parse", "HEAD^{tree}"), ("archive", "HEAD"),
        ("bundle", "create"), ("bundle", "list-heads"),
    ]
    manifest_path = bundle / "app/radar/RELEASE_MANIFEST.json"
    manifest = json.loads(manifest_path.read_text())
    assert (manifest["head"], manifest["tree"]) == (head, tree)
    assert manifest["release_profile"] == "V15_CORE_SINGLE_HEAD"
    assert manifest["provenance"] == {
        "mode": "SINGLE_HEAD", "engineering_head": head, "production_card_update": "disabled_by_default",
    }
    assert {path for path in manifest["managed_assets"]} == {
        f"{builder.S6}/{name}.py" for name in builder.RADAR_SCRIPTS
    }
    assert preflight._runtime_manifest_pin(manifest_path, "1.3.0", os.geteuid()) == hashlib.sha256(
        manifest_path.read_bytes(),
    ).hexdigest()
    quantctl.verify_bundle(bundle)

    generated_plugin = (bundle / "hermes/quant-s5.py").read_text()
    assert all(key in generated_plugin for key in ("QUANT_HERMES_MANIFEST", "QUANT_HERMES_SITE", "QUANT_HERMES_OPERATOR"))
    shim_path = bundle / "hermes/radar_runtime.py"
    shim = ast.parse(shim_path.read_text())
    imports = {
        name for node in ast.walk(shim)
        for name in ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) else [])
    }
    assert imports == {"os", "pathlib"}
    monkeypatch.setenv("QUANT_HERMES_OPERATOR", str(tmp_path / "operator"))
    monkeypatch.setenv("QUANT_HERMES_RADAR", str(tmp_path / "radar"))
    radar_path = runpy.run_path(str(shim_path))["radar_state_path"]
    assert radar_path(tmp_path / "operator") == tmp_path / "radar"
    assert radar_path(tmp_path / "other") == tmp_path / "other-radar-v2"
