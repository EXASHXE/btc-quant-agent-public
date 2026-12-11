from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "infrastructure" / "feishu-relay" / "run_feishu_gateway.py"
SPEC = importlib.util.spec_from_file_location("quant_feishu_dual_env_relay", SCRIPT)
RELAY = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(RELAY)


def _write_config(path: Path, *, enabled: bool, production_enabled: bool = False):
    value = {
        "schema": "QUANT_FEISHU_DUAL_ENV_RELAY_V1",
        "enabled": enabled,
        "app_identity_credential": "quant-feishu-app-identity",
        "environments": {
            "sandbox": {"enabled": False},
            "production": {"enabled": production_enabled},
        },
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_disabled_runtime_exits_without_loading_credentials(tmp_path):
    config = _write_config(tmp_path / "relay.json", enabled=False)
    missing_credentials = tmp_path / "credentials-do-not-exist"
    assert RELAY.main(["--profile", "sandbox", "--transport", "ws", "--config", str(config), "--credentials-dir", str(missing_credentials)]) == 0
    assert not missing_credentials.exists()


def test_production_environment_cannot_be_activated_by_sandbox_package(tmp_path):
    config = _write_config(tmp_path / "relay.json", enabled=True, production_enabled=True)
    missing_credentials = tmp_path / "credentials-do-not-exist"
    assert RELAY.main(["--profile", "sandbox", "--transport", "ws", "--config", str(config), "--credentials-dir", str(missing_credentials)]) == 2
    assert not missing_credentials.exists()


def test_credential_reader_rejects_symlink_and_unprotected_file(tmp_path):
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700)
    os.chmod(credentials, 0o700)
    target = credentials / "target"
    target.write_bytes(b"x" * 32)
    target.chmod(0o400)
    link = credentials / "quant-feishu-sandbox-action-key"
    link.symlink_to(target)
    with pytest.raises(OSError):
        RELAY._read_credential(credentials, link.name)

    link.unlink()
    target.rename(link)
    link.chmod(0o644)
    with pytest.raises(RELAY.BridgeError, match="FEISHU_RELAY_CREDENTIAL_INVALID"):
        RELAY._read_credential(credentials, link.name)


def test_readonly_market_facade_keeps_mutation_state_in_sandbox(tmp_path):
    class Source:
        def latest_cards(self, symbol=None):
            return [symbol or "BTCUSDT"]

        def card_detail(self, card_id):
            return {"card_id": card_id}

        def episode_history(self, episode_id, *, limit=50, before_ms=None, audit_history=False):
            return [episode_id, limit, before_ms, audit_history]

    source_state = tmp_path / "production-market"
    source_state.mkdir()
    sandbox_state = tmp_path / "sandbox-state"
    sandbox_state.mkdir(mode=0o700)
    facade = RELAY.ReadOnlyMarketFacade(Source(), sandbox_state)
    assert facade.state == sandbox_state
    assert facade.public_snapshot_revision() is None
    assert facade.public_history_path is None
    source = Source()
    source.state = source_state
    db = source_state / "decision.sqlite"
    db.touch(mode=0o400)
    bound = RELAY.ReadOnlyMarketFacade(source, sandbox_state)
    assert bound.public_history_path == source_state / "public_history_4h.json"
    assert bound.public_snapshot_revision() is not None
    assert facade.latest_cards("ETHUSDT") == ["ETHUSDT"]
    assert facade.card_detail("fixture") == {"card_id": "fixture"}
    assert facade.episode_history("episode", limit=3) == ["episode", 3, None, False]
    assert not hasattr(facade, "save")
    assert not hasattr(facade, "write")
