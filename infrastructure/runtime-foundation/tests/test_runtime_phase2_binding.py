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
    from quant_core.cli import state_path
    from quant_agent_bridge.cli import state_path as bridge_state_path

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
