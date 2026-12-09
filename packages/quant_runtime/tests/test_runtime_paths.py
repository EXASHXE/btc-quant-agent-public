from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from quant_runtime import RuntimeConfig, RuntimeConfigError, RuntimePaths


def config(profile="linux_standard", paths=None):
    return {
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": profile,
        "environment": "test",
        "paths": {} if paths is None else paths,
        "credentials_mode": "private_directory" if profile == "wsl2" else "systemd_load_credential",
    }


def legacy_paths(root):
    return {
        "app": str(root / "etc/quant-s6-radar"),
        "config": str(root / "etc/quant-s6-radar"),
        "operator": str(root / "legacy/legacy-v080"),
        "radar": str(root / "legacy/legacy-v080-radar-v2"),
        "workspace": str(root / "workspace"),
        "delivery": str(root / "legacy/legacy-v080"),
        "cache": str(root / "legacy/legacy-v080-radar-v2/radar-v2/live_public"),
        "logs": str(root / "logs"),
        "run": str(root / "run"),
        "python_env": str(root / "legacy/legacy-v080-venv"),
        "public_history": str(root / "legacy/legacy-v080/public_history_4h.json"),
    }


def resolve(document, env=None):
    return RuntimePaths.from_config(RuntimeConfig.from_mapping(document), environ=env or {})


@pytest.mark.parametrize("key", [
    "trade_mode", "S9", "strategy", "radar_enabled", "ai_advisory_enabled", "Holdout",
    "owner_approval", "password",
])
def test_reject_authorization_and_secret_fields(key):
    secret = "unprintable-example-secret"
    for doc in (config() | {key: secret}, config(paths={key: secret})):
        with pytest.raises(RuntimeConfigError) as rejected:
            resolve(doc)
        assert secret not in str(rejected.value)
        assert key not in str(rejected.value)


@pytest.mark.parametrize("field,value", [
    ("schema", "QUANT_RUNTIME_CONFIG_V2"), ("profile", "missing"), ("profile", []),
    ("environment", "enabled"), ("credentials_mode", "anything"),
])
def test_reject_unsupported_field_values(field, value):
    with pytest.raises(RuntimeConfigError):
        resolve(config() | {field: value})


@pytest.mark.parametrize("field", ["schema", "profile", "environment", "paths", "credentials_mode"])
def test_require_all_infrastructure_fields(field):
    doc = config()
    del doc[field]
    with pytest.raises(RuntimeConfigError):
        resolve(doc)


@pytest.mark.parametrize("path", ["relative", "/tmp/../etc", "/tmp/./etc", "/tmp//etc", "//tmp", "/tmp/"])
def test_reject_unnormalized_paths(path):
    with pytest.raises(RuntimeConfigError, match="normalized"):
        resolve(config(paths={"root": path}))


def test_config_from_file_is_strict_and_redacts_inputs(tmp_path):
    import json

    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(config(paths={"root": "/tmp/private-path-example"})))
    parsed = RuntimeConfig.from_file(path)
    assert parsed == RuntimeConfig.from_mapping(config(paths={"root": "/tmp/private-path-example"}))
    assert "private-path-example" not in repr(parsed)
    with pytest.raises(FrozenInstanceError):
        parsed.profile = "legacy"
    with pytest.raises(TypeError):
        parsed.paths["root"] = tmp_path
    path.write_text('{"schema":"sensitive-value", "schema":"again"}')
    with pytest.raises(RuntimeConfigError, match="duplicate") as error:
        RuntimeConfig.from_file(path)
    assert "sensitive-value" not in str(error.value)
    path.write_text('{"paths":"sensitive-value"')
    with pytest.raises(RuntimeConfigError) as error:
        RuntimeConfig.from_file(path)
    assert "sensitive-value" not in str(error.value)


def test_standard_paths_and_systemd_credential_injection():
    paths = resolve(config(), {"CREDENTIALS_DIRECTORY": "/run/credentials/quant-radar.service"})
    assert paths.runtime_config == Path("/etc/quant/runtime.json")
    assert paths.releases == Path("/opt/quant/releases")
    assert paths.current == Path("/opt/quant/current")
    assert paths.bin == Path("/opt/quant/bin")
    assert paths.python_env == Path("/opt/quant/current/venv")
    assert paths.operator == Path("/var/lib/quant/operator")
    assert paths.radar == Path("/var/lib/quant/radar")
    assert paths.public_history == Path("/var/lib/quant/workspace/public_history_4h.json")
    assert paths.delivery == Path("/var/lib/quant/delivery")
    assert paths.cache == Path("/var/cache/quant/rolling")
    assert paths.logs == Path("/var/log/quant")
    assert paths.locks == Path("/run/quant/locks")
    assert paths.sockets == Path("/run/quant/sockets")
    assert paths.credentials_directory == Path("/run/credentials/quant-radar.service")


def test_legacy_uses_only_explicit_locations(tmp_path):
    explicit = legacy_paths(tmp_path)
    doc = config("legacy", explicit)
    paths = resolve(doc, {"HOME": "/another-user"})
    assert paths.operator == Path(explicit["operator"])
    assert paths.legacy_operator_config == paths.operator / "config.json"
    assert paths.config == paths.app == Path(explicit["config"])
    assert paths.delivery == paths.operator
    assert paths.bin == Path(explicit["python_env"]) / "bin"
    assert paths.public_history == Path(explicit["public_history"])
    assert paths.releases is None and paths.current is None
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(RuntimeConfigError, match="missing"):
        paths.validate(require_existing=True)
    for name, path in explicit.items():
        if name != "public_history":
            Path(path).mkdir(parents=True, exist_ok=True)
    paths.validate(require_existing=True)
    with pytest.raises(RuntimeConfigError, match="already be provisioned"):
        paths.ensure_layout(root=tmp_path)
    del explicit["public_history"]
    with pytest.raises(RuntimeConfigError, match="missing"):
        resolve(doc)


@pytest.mark.parametrize("field,suffix", [
    ("workspace", "legacy/legacy-v080"),
    ("workspace", "legacy/legacy-v080/sub"),
    ("radar", "legacy"),
    ("cache", "legacy/legacy-v080-radar-v2/radar-v2/research_offline"),
    ("public_history", "wrong/public_history_4h.json"),
    ("logs", "holdout/logs"),
    ("logs", ".quant-research-data/logs"),
    ("logs", "final_holdout.sqlite/child"),
])
def test_reject_unsafe_legacy_paths(tmp_path, field, suffix):
    doc = config("legacy", legacy_paths(tmp_path) | {field: str(tmp_path / suffix)})
    with pytest.raises(RuntimeConfigError):
        resolve(doc)


def test_wsl2_defaults_and_explicit_xdg_under_temporary_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(key, raising=False)
    parsed = RuntimeConfig.from_mapping(config("wsl2"))
    paths = RuntimePaths.from_config(parsed)
    assert paths.config == tmp_path / ".config/quant"
    assert paths.operator == tmp_path / ".local/share/quant/operator"
    assert paths.app == tmp_path / ".local/share/quant/app"
    assert paths.cache == tmp_path / ".cache/quant/rolling"
    assert paths.logs == tmp_path / ".local/state/quant/log"
    assert paths.run == tmp_path / ".local/state/quant/run"
    assert paths.credentials_directory == tmp_path / ".config/quant/credentials"
    assert list(tmp_path.iterdir()) == []
    xdg = RuntimePaths.from_config(parsed, environ={
        "HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
    })
    assert xdg.public_history == tmp_path / "data/quant/workspace/public_history_4h.json"
    assert xdg.run == tmp_path / "runtime/quant"
    with pytest.raises(RuntimeConfigError):
        RuntimePaths.from_config(parsed, environ={})
    with pytest.raises(RuntimeConfigError):
        RuntimePaths.from_config(parsed, environ={"HOME": str(tmp_path), "XDG_DATA_HOME": "relative"})
    with pytest.raises(RuntimeConfigError, match="overlap"):
        RuntimePaths.from_config(parsed, environ={
            "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "data"),
        })


@pytest.mark.parametrize("profile", ["linux_standard", "wsl2"])
def test_ensure_layout_creates_only_directories_and_is_idempotent(tmp_path, profile):
    doc = config(profile, {"root": str(tmp_path)} if profile == "linux_standard" else {})
    paths = resolve(doc, {"HOME": str(tmp_path)})
    paths.validate()
    assert not list(tmp_path.iterdir())
    with pytest.raises(RuntimeConfigError, match="outside"):
        paths.ensure_layout(root=tmp_path / "unrelated")
    assert not list(tmp_path.iterdir())
    paths.ensure_layout(root=tmp_path)
    before = {p: p.stat().st_ino for p in tmp_path.rglob("*")}
    paths.ensure_layout(root=tmp_path)
    assert before == {p: p.stat().st_ino for p in tmp_path.rglob("*")}
    assert before and all(path.is_dir() for path in before)
    assert paths.workspace.is_dir() and paths.releases.is_dir() and paths.locks.is_dir()
    assert not paths.public_history.exists() and not paths.runtime_config.exists()
    assert not paths.current.exists() and not paths.python_env.exists()
    if profile == "wsl2":
        assert not paths.credentials_directory.exists()
        paths.credentials_directory.mkdir(mode=0o755)
        paths.credentials_directory.chmod(0o755)
        with pytest.raises(RuntimeConfigError, match="owner-only"):
            paths.validate()
        paths.credentials_directory.chmod(0o500)
    paths.validate(require_existing=True)


def test_layout_rejects_symlinks_and_file_collisions(tmp_path):
    root = tmp_path / "layout"
    root.mkdir()
    target = tmp_path / "other"
    target.mkdir()
    (root / "var").symlink_to(target, target_is_directory=True)
    paths = resolve(config(paths={"root": str(root)}))
    with pytest.raises(RuntimeConfigError, match="unsafe"):
        paths.ensure_layout(root=root)
    assert not list(target.iterdir())
    (root / "var").unlink()
    paths.ensure_layout(root=root)
    paths.public_history.mkdir()
    with pytest.raises(RuntimeConfigError, match="collides"):
        paths.validate()


def test_hermes_paths_version_independent_linux_standard_and_wsl2(tmp_path):
    std_cfg = RuntimeConfig.from_mapping({
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": "linux_standard",
        "environment": "production",
        "paths": {"root": str(tmp_path)},
        "credentials_mode": "systemd_load_credential",
        "hermes": {},
    })
    std = RuntimePaths.from_config(std_cfg, environ={})
    assert std.hermes is not None
    assert std.hermes.install_root == tmp_path / "usr/local/lib/hermes-agent"
    assert std.hermes.releases == tmp_path / "opt/hermes/releases"
    assert std.hermes.home == tmp_path / "var/lib/hermes"
    assert std.hermes.plugins == tmp_path / "var/lib/hermes/plugins"
    assert std.hermes.callback_socket == tmp_path / "run/quant/sockets/feishu-callback.sock"
    assert std.hermes.runs_port == 8642
    std.ensure_layout(root=tmp_path)
    assert std.hermes.releases.is_dir()
    assert std.hermes.home.is_dir()
    assert std.hermes.plugins.is_dir()

    wsl_home = tmp_path / "home"
    wsl_home.mkdir(mode=0o700)
    wsl_cfg = RuntimeConfig.from_mapping({
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": "wsl2",
        "environment": "development",
        "paths": {},
        "credentials_mode": "private_directory",
        "hermes": {"runs_port": 8643},
    })
    wsl = RuntimePaths.from_config(wsl_cfg, environ={"HOME": str(wsl_home)})
    assert wsl.hermes is not None
    assert wsl.hermes.install_root == wsl_home / ".local/share/hermes/current"
    assert wsl.hermes.home == wsl_home / ".local/share/hermes/home"
    assert wsl.hermes.runs_port == 8643


def test_hermes_paths_reject_overlap_and_protected_namespaces(tmp_path):
    with pytest.raises(RuntimeConfigError, match="overlap"):
        RuntimePaths.from_config(
            RuntimeConfig.from_mapping({
                "schema": "QUANT_RUNTIME_CONFIG_V1",
                "profile": "linux_standard",
                "environment": "test",
                "paths": {"root": str(tmp_path)},
                "credentials_mode": "systemd_load_credential",
                "hermes": {"home": str(tmp_path / "var/lib/quant/operator")},
            }),
            environ={},
        )
    with pytest.raises(RuntimeConfigError, match="protected"):
        RuntimePaths.from_config(
            RuntimeConfig.from_mapping({
                "schema": "QUANT_RUNTIME_CONFIG_V1",
                "profile": "linux_standard",
                "environment": "test",
                "paths": {"root": str(tmp_path)},
                "credentials_mode": "systemd_load_credential",
                "hermes": {"home": str(tmp_path / "holdout/hermes")},
            }),
            environ={},
        )
