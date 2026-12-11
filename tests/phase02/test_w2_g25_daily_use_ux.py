"""Offline standing approvals, host bootstrap and ingress config binding."""

import json
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
import test_runtime
from test_runtime_foundation_release import manifest as runtime_manifest_fixture
from test_w2_g2_native_runtime_5sym import load_infra

from quant_transport.layer2 import MAX_APPROVAL_MS, Layer2Policy
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

pki = test_runtime.pki

NOW = datetime(2026, 12, 2, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


def _private(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


def _document(path, data):
    return _private(path, json.dumps(data).encode())


@pytest.fixture
def host(tmp_path, pki, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
                 "QUANT_RUNTIME_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    bootstrap = load_infra(monkeypatch, "bootstrap_daily_use")
    cert, _ = pki
    source = tmp_path / "ca-source.pem"
    source.write_bytes(b"\xff certificate comments\r\n" + cert.read_bytes().replace(b"\n", b"\r\n"))
    config, operator = tmp_path / "etc", tmp_path / "operator"
    radar = tmp_path / "operator-radar-v2"
    for directory in (config, operator):
        directory.mkdir(mode=0o700)
    credential = config / "fixture-credential.json"
    _document(credential, {"api_key": "fixture_key_only_0001", "api_secret": "fixture_secret_only_0001"})
    feishu = {"app_id": "cli_synthetic", "app_secret": "fixture_feishu_only",
              "receive_id": "oc_fixture_destination", "receive_id_type": "chat_id"}
    _document(operator / "feishu.json", feishu)
    _document(config / "guardian-feishu.json", feishu | {"receive_id": "oc_fixture_guardian"})
    release = tmp_path / "fixture-release.json"
    preflight = load_infra(monkeypatch, "preflight_radar")
    release.write_text(json.dumps(runtime_manifest_fixture(preflight)))
    args = ["--config-dir", str(config), "--state-dir", str(radar), "--ca-source", str(source),
            "--credential-path", str(credential), "--release-manifest", str(release)]
    monkeypatch.setattr(bootstrap, "datetime", FixedClock)
    return bootstrap, args, config, operator, radar, credential


class FixedClock(datetime):
    @classmethod
    def now(cls, tz):
        return NOW.astimezone(tz)


def test_bootstrap_generates_both_universes_and_passes_preflight(host, monkeypatch, capsys):
    bootstrap, args, config, operator, radar, credential = host
    selected = ["--approve-layer2", "--approve-recurrence", "--enable-guardian",
                "--enable-ingress", "--recipient-open-id", "ou_fixture_owner"]
    assert bootstrap.main([*args, *selected, "--dry-run"]) == 0
    assert not radar.exists()
    assert not (config / "certs").exists()
    assert not (operator / "config.json").exists()
    assert "<config-dir>" in capsys.readouterr().out

    def run_probe(cmd):
        if "-c" in cmd and "verify_runtime_release" in cmd[cmd.index("-c") + 1]:
            # The synthetic release has no installed asset list. Verify its exact pin here.
            assert sha256(Path(cmd[-2]).read_bytes()).hexdigest() == cmd[-1]
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)

    preflight = load_infra(monkeypatch, "preflight_radar")
    for universe, symbols, count in (("5sym", DAILY_USE_SYMBOLS, 63), ("3sym", SYMBOLS, 39)):
        assert bootstrap.main([*args, *selected, "--universe", universe]) == 0
        summary = capsys.readouterr().out
        assert str(config) not in summary and "fixture_secret_only" not in summary
        market_path = operator / "config.json"
        approval_path = config / "layer2-readonly-approval.json"
        recurrence_path = config / "owner-recurrence-v2.json"
        manifest_path = config / "RELEASE_MANIFEST.json"
        market = json.loads(market_path.read_bytes())
        approval = json.loads(approval_path.read_bytes())
        recurrence = json.loads(recurrence_path.read_bytes())
        guardian = json.loads((config / "owner-guardian.json").read_bytes())
        ingress = json.loads((config / "owner-feishu-ingress.json").read_bytes())
        ca = Path(approval["ca_path"])

        assert market["symbols"] == list(symbols) and market["budget"]["max_requests"] == count
        assert market["advisory_v3"]["advisory_version"] == "v2"
        assert "s9" not in market
        assert guardian["layer2"] == ingress["layer2"] == market["layer2"]
        assert guardian["state"] == ingress["radar_state"] == str(radar)
        assert ingress["state"] == str(operator)
        assert ca.name == "static-layer2-ca-20261202.pem"
        assert ca.read_bytes().isascii() and b"comments" not in ca.read_bytes()
        for path, digest in (
            (ca, approval["ca_sha256"]), (credential, approval["credential_sha256"]),
            (approval_path, market["layer2"]["approval_sha256"]), (market_path, recurrence["config_sha256"]),
            (manifest_path, recurrence["release_manifest_sha256"]),
            (operator / "feishu.json", recurrence["feishu_config_sha256"]),
            (config / "guardian-feishu.json", guardian["feishu_config_sha256"]),
        ):
            info = path.stat()
            assert (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, info.st_nlink) == (0o600, 0, 0, 1)
            assert sha256(path.read_bytes()).hexdigest() == digest
        for directory in (config, operator, radar, ca.parent):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert Layer2Policy.parse(market["layer2"]).status(NOW_MS, symbols=symbols) == "LAYER2_LIVE_READONLY_AUTHORIZED"
        assert datetime.fromisoformat(recurrence["valid_until_utc"]) - NOW == timedelta(days=365)
        report = preflight.run_preflight(
            state_dir=operator, venv_dir=Path(sys.prefix), approval_path=recurrence_path,
            expected_cadence="15m-5m", release_manifest_path=manifest_path, now=NOW, runner=run_probe,
        )
        assert report["ok"], report["checks"]
        assert report["checks"]["layer1_scope"]["planned_gets"] == count
        assert report["checks"]["personal_config"]["layer2_status"] == "LAYER2_LIVE_READONLY_AUTHORIZED"
        mtimes = {path: path.stat().st_mtime_ns for path in (ca, market_path, approval_path, recurrence_path)}
        assert bootstrap.main([*args, "--universe", universe]) == 0
        assert {path: path.stat().st_mtime_ns for path in mtimes} == mtimes
        manifest_path.chmod(0o644)
        assert bootstrap.main([*args, "--universe", universe]) == 0
        assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600


def test_standing_expiry_revocation_and_recurring_pins(host):
    bootstrap, args, config, operator, _, _ = host
    assert bootstrap.main([*args, "--approve-layer2", "--approve-recurrence"]) == 0
    approval_path = config / "layer2-readonly-approval.json"
    approval = json.loads(approval_path.read_bytes())
    assert approval["expires_ms"] - approval["not_before_ms"] == MAX_APPROVAL_MS == 31_536_000_000
    policy = Layer2Policy.parse(json.loads((operator / "config.json").read_bytes())["layer2"])
    assert policy.status(approval["expires_ms"] - 1) == "LAYER2_LIVE_READONLY_AUTHORIZED"
    assert policy.status(approval["expires_ms"]) == "LAYER2_NOT_AUTHORIZED"
    for changes in ({"expires_ms": approval["expires_ms"] + 1}, {"expires_ms": NOW_MS}, {"revoked": True}):
        pin = _document(approval_path, approval | changes)
        assert policy.status(NOW_MS) == "LAYER2_NOT_AUTHORIZED"
        updated = Layer2Policy.parse({"mode": "LIVE_READONLY", "enabled": True, "approval_path": str(approval_path),
                                      "approval_sha256": pin})
        assert updated.status(NOW_MS) == "LAYER2_NOT_AUTHORIZED"

    recurrence_path = config / "owner-recurrence-v2.json"
    recurrence = json.loads(recurrence_path.read_bytes())
    verify = {"approval_path": recurrence_path, "config_path": operator / "config.json",
                  "release_manifest_path": config / "RELEASE_MANIFEST.json", "now": NOW, "expected_cadence": "15m-5m"}
    assert bootstrap.run_radar.validate_approval(**verify).valid_until_utc == NOW + timedelta(days=365)
    for update, message in (
        ({"revoked": True}, "revoked"),
        ({"valid_until_utc": (NOW + timedelta(days=365, milliseconds=1)).isoformat()}, "365 days"),
        ({"release_manifest_sha256": "0" * 64}, "release manifest pin mismatch"),
        ({"config_sha256": "0" * 64}, "config_sha256 mismatch"),
    ):
        _document(recurrence_path, recurrence | update)
        with pytest.raises(bootstrap.run_radar.ApprovalError, match=message):
            bootstrap.run_radar.validate_approval(**verify)
    _document(recurrence_path, recurrence | {"revoked": True})
    assert bootstrap.main(args) == 0
    assert json.loads(approval_path.read_bytes())["revoked"] is True
    assert json.loads(recurrence_path.read_bytes())["revoked"] is True


def test_bootstrap_opt_in_advisory_render_mode_and_hermes_cred_perms(host, tmp_path, monkeypatch):
    bootstrap, args, _, operator, _, _ = host
    # Default omits render_mode (DUAL_CARD default preserved).
    assert bootstrap.main(args) == 0
    default_market = json.loads((operator / "config.json").read_bytes())
    assert "render_mode" not in default_market["advisory_v3"]

    cred_dir = tmp_path / "hermes-creds"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / "quant-hermes-runs"
    cred_file.write_bytes(b"fixture-hermes-token-0001")
    cred_file.chmod(0o600)
    assert bootstrap.main([
        *args,
        "--advisory-render-mode", "UNIFIED_PREMIUM_V4",
        "--hermes-credentials-dir", str(cred_dir),
    ]) == 0
    unified_market = json.loads((operator / "config.json").read_bytes())
    assert unified_market["advisory_v3"]["render_mode"] == "UNIFIED_PREMIUM_V4"
    assert unified_market["advisory_v3"]["advisory_version"] == "v2"
    preflight = load_infra(monkeypatch, "preflight_radar")
    report = preflight._check_personal_config(operator, "S3_PLAN_A", expected_uid=0)
    assert report["status"] == "PASS", report["errors"]

    # Bad credential file permissions must fail closed.
    cred_file.chmod(0o644)
    assert bootstrap.main([*args, "--hermes-credentials-dir", str(cred_dir)]) == 1
