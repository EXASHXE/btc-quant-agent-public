"""Offline acceptance tests. The HTTP and service boundaries never reach a host."""

import ast
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import types
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import OpenerDirector

import pytest

from quant_runtime import cli, release
from quant_runtime.layout import ENVS, UNITS

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "packages/quant_runtime/src"
TOKEN = "test-only-sensitive-value"
PRIVATE = "sensitive-response-never-print"


def test_stdlib_entrypoint():
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module]
            else:
                continue
            assert all(name.split(".")[0] in sys.stdlib_module_names for name in names), path
    script = """
import sys
sys.path.insert(0,sys.argv[1])
import quant_runtime, quant_runtime.cli
assert not {'fastapi','uvicorn','numpy','pandas','quant_api','quant_research'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script, str(SRC)], check=True)
    wrapper = REPO / release.INFRA / "quant-ops.sh"
    result = subprocess.check_output(
        [str(wrapper), "pair", "--offline", "--json"],
        cwd="/",
        env={"PATH": os.environ["PATH"]},
        text=True,
    )
    assert json.loads(result)["mode"] == "offline"


@pytest.fixture
def host(monkeypatch, tmp_path):
    # Preserve the real preflight probes, request method, URL and headers.
    state = types.SimpleNamespace(
        funnel="off",
        health=True,
        pair_status=201,
        auth_negative=401,
        auth_positive=200,
        pin=None,
        calls=[],
        commands=[],
        code="once-123",
    )

    def respond(self, req, *args, **kwargs):
        state.calls.append(req)
        path = urlsplit(req.full_url).path
        auth = req.get_header("Authorization")
        if path == "/v1/auth/pair":
            assert auth == "Bearer " + TOKEN and req.get_method() == "POST"
            assert json.loads(req.data) == {"ttl_sec": 120}
            status, body = state.pair_status, {"code": state.code}
        elif path == "/v1/health":
            status = 200 if state.health else 503
            body = {"liveness": "OK", "trade_mode": "DISABLED", "auth_mode": "BEARER_TOKEN"}
            if state.pin:
                body["build_pin"] = (
                    state.pin.resolve().name if isinstance(state.pin, Path) else state.pin
                )
        else:
            assert path in ("/v1/ops", "/v1/events")
            status = state.auth_positive if auth == "Bearer " + TOKEN else state.auth_negative
            body = {"freshness_status": "AVAILABLE"}
        data = io.BytesIO(json.dumps(body | {"secret": PRIVATE, "reason": TOKEN}).encode())
        data.status = status
        if status >= 400:
            raise HTTPError(req.full_url, status, PRIVATE, {}, data)
        return data

    def runner(args):
        state.commands.append(args)
        if args[0] == "tailscale":
            assert args == ["tailscale", "serve", "status"]
            output = "http://127.0.0.1:8765\nFunnel " + state.funnel + "\n" + PRIVATE
        else:
            assert args[0] == "systemctl"
            output = str(tmp_path / "vps/current") if args[1] == "show" else "active"
        return subprocess.CompletedProcess(args, 0, output, TOKEN)

    state.runner = runner
    monkeypatch.setattr(OpenerDirector, "open", respond)
    monkeypatch.setenv("QUANT_API_TOKEN", TOKEN)
    monkeypatch.setenv("TRADE_MODE", "DISABLED")
    return state


@pytest.fixture
def invoke(host, capsys):
    def call(*args, expected=0):
        code = cli.main([*map(str, args), "--json"], runner=host.runner)
        out, err = capsys.readouterr()
        assert not err
        assert TOKEN not in out and PRIVATE not in out
        result = json.loads(out)
        assert code == result["exit_code"] == expected, result
        assert result["ok"] is (expected == 0)
        return result

    return call


@pytest.fixture
def source(tmp_path):
    # Tiny, explicitly inert helper programs for exercising real process lifetimes.
    src = tmp_path / "src"
    for project in release.PROJECTS:
        package = src / project / "src" / Path(project).name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text('__version__ = "1.3.0"\n')
        if package.name == "quant_core":
            (package / "cli.py").write_text("")
        if package.name == "quant_api":
            for file in ("app.py", "pilot1_feed.py"):
                (package / file).write_text("import time\ntime.sleep(60)\n")
    infra = src / release.INFRA
    infra.mkdir(parents=True)
    for file in (*UNITS, "preflight_vps_deploy.py"):
        shutil.copyfile(REPO / release.INFRA / file, infra / file)
    shutil.copytree(REPO / release.INFRA / "env.example", infra / "env.example")
    return src


@pytest.fixture
def dev(tmp_path, source, invoke):
    root = tmp_path / "app"
    invoke("install", "--profile", "dev", "--root", root, "--repo-src", source)
    return root


@pytest.mark.parametrize("profile", ["dev", "vps"])
def test_install_rehearsal(tmp_path, profile, invoke, host):
    root, state, units = tmp_path / "app", tmp_path / "state", tmp_path / "units"
    args = [
        "install",
        "--profile",
        profile,
        "--root",
        root,
        "--state-root",
        state,
        "--repo-src",
        REPO,
        "--systemd-dir",
        units,
    ]
    dry = invoke(*args, "--dry-run")
    assert not list(tmp_path.iterdir())
    assert "--host 127.0.0.1" in dry["preview"][UNITS[0]]
    first = invoke(*args)
    assert (root / "current").resolve() == root / "releases" / first["current"]
    assert (root / "current/packages/quant_research").exists() == (profile == "dev")
    assert state.is_dir() and not (root / "state").exists()
    for path in (root, state, root / "etc", root / "run", root / "releases"):
        assert stat.S_IMODE(path.stat().st_mode) in (0o700, 0o750)
    for unit in UNITS:
        text = (units / unit).read_text()
        assert str(root / "current") in text and str(state) in text
        assert "LIVE_OWNER_CONFIRMED" not in text and "exchange.env" not in text
        assert "QUANT_MODE" in text
    api = (root / "etc/api.env").read_text()
    assert len(api.split("QUANT_API_TOKEN=")[1].strip()) == 43
    before = {}
    for key in ENVS:
        path = root / f"etc/{key}.env"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with path.open("a") as stream:
            stream.write(f"# {TOKEN}\n")
        before[path] = path.stat().st_ino, path.read_text()
    again = invoke(*args)
    assert again["current"] == first["current"] and again["create_env"] == []
    assert all(before[p] == (p.stat().st_ino, p.read_text()) for p in before)
    assert not host.commands and not host.calls
    status = invoke("status", "--root", root)
    assert status["current"] == first["current"] and status["profile"] == profile
    assert status["ops"]["freshness_status"] == "AVAILABLE"
    assert status["health"]["liveness"] == "OK" and status["funnel"] == "OFF"


def test_upgrade_and_rollback(dev, source, invoke, host):
    state = dev / "state/terminal/terminal_app.sqlite"
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        db.execute("CREATE TABLE preserved(value TEXT)")
    before = state.stat().st_mtime_ns, state.read_bytes()
    pin = (dev / "current").resolve().name
    invoke("rollback", "--root", dev, expected=2)
    app = source / "apps/quant_api/src/quant_api/app.py"
    app.write_text("# second\n")
    args = ["upgrade", "--root", dev, "--target", source]
    invoke(*args, "--dry-run")
    assert not host.calls and len(list((dev / "releases").iterdir())) == 1
    second = invoke(*args)
    assert second["previous"] == pin and second["current"] != pin
    assert (dev / "previous").resolve().name == pin
    assert len(host.calls) == 6
    metadata = (dev / "release_state.json").read_bytes()
    app.write_text("# third\n")
    host.health = False
    failure = invoke(*args, expected=3)
    assert failure["rolled_back"] and (dev / "current").resolve().name == second["current"]
    assert (dev / "release_state.json").read_bytes() == metadata
    assert (dev / "previous").resolve().name == pin
    host.health = True
    host.pin = second["current"]
    assert invoke(*args, expected=3)["rolled_back"]
    host.pin = pin
    restored = invoke("rollback", "--root", dev)
    assert restored["current"] == pin and restored["previous"] == second["current"]
    assert (state.stat().st_mtime_ns, state.read_bytes()) == before
    assert list(state.parent.iterdir()) == [state]
    (source / "packages/quant_core/src/quant_core/__init__.py").write_text('__version__="9"')
    assert invoke(*args, "--skip-health", expected=2)["error"] == "CORE_INCOMPATIBLE"
    assert (dev / "current").resolve().name == pin


def test_git_pin_and_skipped_health(dev, host, invoke):
    sha = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
    report = invoke("upgrade", "--root", dev, "--target", sha, "--skip-health")
    assert report["current"] == sha and not report["health_checked"]
    assert (dev / "current").resolve().name == sha
    assert not (dev / "current/.git").exists()
    invoke("rollback", "--root", dev, "--skip-health")
    assert not host.calls


def test_running_upgrade_recovery(dev, source, host, invoke):
    first = (dev / "current").resolve().name
    host.pin = dev / "current"
    host.auth_positive = 401
    (source / "apps/quant_api/src/quant_api/app.py").write_text("import time\ntime.sleep(61)\n")
    args = ["upgrade", "--root", dev, "--target", source]
    try:
        invoke("up", "--root", dev)
        first_pid = (dev / "run/api.pid").read_bytes()
        assert invoke(*args, expected=5)["rolled_back"]
        assert (dev / "current").resolve().name == first
        assert (dev / "run/api.pid").read_bytes() != first_pid
        assert invoke("status", "--root", dev)["services"][UNITS[0]] == "active"
        host.auth_positive = 200
        assert invoke(*args)["previous"] == first
        assert invoke("rollback", "--root", dev)["current"] == first
    finally:
        invoke("down", "--root", dev)


def test_doctor(dev, host, invoke):
    args = ["doctor", "--root", dev]
    exchange = dev / "etc/exchange.env"
    assert "TRADE_API_KEY=NOT_CONFIGURED" in exchange.read_text()
    exchange.write_text(f"TRADE_MODE=DISABLED\nTRADE_API_KEY={TOKEN}\nTRADE_API_SECRET={PRIVATE}\n")
    before = {p: p.stat().st_mtime_ns for p in dev.rglob("*")}
    report = invoke(*args)
    assert report["exchange"] == {
        "trade_mode": "DISABLED",
        "credentials_configured": True,
        "j4_ready": False,
    }
    assert report["core"] and report["storage"] and report["preflight_exit"] == 0
    assert before == {p: p.stat().st_mtime_ns for p in dev.rglob("*")}
    exchange.chmod(0o644)
    assert not invoke(*args, expected=10)["env_permissions"]["exchange"]
    exchange.chmod(0o600)
    host.funnel = "ON"
    assert invoke(*args, expected=6)["funnel"] == "ON_OR_AMBIGUOUS"
    invoke("status", "--root", dev, expected=6)
    assert invoke(*args, "--skip-tailscale")["funnel"] == "SKIPPED"
    host.funnel = "off"
    host.auth_negative = 200
    invoke(*args, expected=4)
    host.auth_negative, host.auth_positive = 401, 403
    invoke(*args, expected=5)
    host.auth_positive = 200
    with closing(sqlite3.connect(dev / "state/terminal/terminal_app.sqlite")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sentinel(a)")
    assert not invoke(*args, expected=12)["storage"]


def test_systemctl_guardrails(tmp_path, source, host, invoke, monkeypatch):
    root = tmp_path / "vps"
    invoke("install", "--profile", "vps", "--repo-src", source, "--root", root)
    args = ["up", "--root", root]
    invoke(*args, "--trade-mode", "LIVE_OWNER_CONFIRMED", expected=2)
    invoke(*args, "--dry-run")
    assert not host.commands
    host.funnel = "on"
    invoke(*args, expected=2)
    assert not any(call[1] in ("restart", "stop") for call in host.commands)
    host.funnel = "off"
    invoke(*args)
    assert host.commands[-1] == ["systemctl", "restart", UNITS[0]]
    invoke(*args, "--trade-mode", "SIMULATION")
    assert host.commands[-1] == ["systemctl", "restart", *UNITS]
    invoke("down", "--root", root)
    assert host.commands[-1] == ["systemctl", "stop", *UNITS]
    monkeypatch.setenv("TRADE_MODE", "LIVE_OWNER_CONFIRMED")
    assert invoke(*args, expected=2)["error"] == "UNSAFE_TRADE_MODE"


def test_dev_processes(dev, invoke):
    args = ["up", "--root", dev, "--trade-mode", "SIMULATION"]
    try:
        invoke(*args)
        api = dev / "run/api.pid"
        pilot = dev / "run/pilot.pid"
        previous = api.read_bytes(), pilot.read_bytes()
        pid = json.loads(previous[0])["pid"]
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        assert b"--host\x00127.0.0.1\x00" in cmd and b"--pilot-observer" in cmd
        assert TOKEN.encode() not in cmd
        invoke(*args)
        assert previous == (api.read_bytes(), pilot.read_bytes())
        invoke("up", "--root", dev)
        assert api.exists() and not pilot.exists()
    finally:
        invoke("down", "--root", dev)
    assert not list((dev / "run").iterdir())
    api.write_text(json.dumps({"pid": os.getpid(), "start": "stale"}))
    api.chmod(0o600)
    invoke("down", "--root", dev)
    assert not api.exists()


def test_pairing(host, invoke, capsys):
    result = invoke("pair")
    assert parse_qs(urlsplit(result["uri"]).query)["code"] == [host.code]
    assert result["uri"].startswith("quant-pair://v1?")
    host.code = TOKEN
    invoke("pair", expected=2)
    host.pair_status = 401
    invoke("pair", expected=2)
    host.pair_status = 404
    assert invoke("pair")["fallback"]
    calls = len(host.calls)
    offline = invoke("pair", "--offline")
    assert offline["requires_manual_token"] and offline["warning"] and not offline["fallback"]
    assert cli.main(["pair", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "QUANT PAIRING" in out and "quant-pair://v1?" in out and TOKEN not in out
    invoke("pair", "--ttl-sec", "0", expected=2)
    assert len(host.calls) == calls


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8765",
        "https://0.0.0.0",
        "http://remote",
        f"https://{TOKEN}@localhost",
        f"http://localhost?token={TOKEN}",
    ],
)
def test_reject_unsafe_urls(url, invoke, host):
    invoke("pair", "--base-url", url, expected=2)
    assert not host.calls


def test_paths_and_symlinks(tmp_path, source, invoke):
    args = ["install", "--profile", "dev", "--repo-src", source, "--root"]
    for bad in ("/", "relative", str(tmp_path) + "/../app", tmp_path / "holdout"):
        invoke(*args, bad, expected=2)
    root = tmp_path / "app"
    root.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (root / "etc").symlink_to(target)
    invoke(*args, root, expected=2)
    assert not list(target.iterdir())
    (root / "etc").unlink()
    invoke(*args, root, "--state-root", root / "releases", expected=2)
    (root / "current").symlink_to(target)
    invoke(*args, root, expected=2)


def test_lazy_namespaces(dev, invoke, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_has_research_module", lambda: False)
    assert invoke("research", "catalog", expected=2)["error"] == "RESEARCH_EXTRA_NOT_INSTALLED"
    monkeypatch.setattr(cli, "_has_research_module", lambda: True)
    recorded = []

    def fake_run(cmd, check=False, env=None):
        recorded.append((cmd, check))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli.main(["research", "submit", "--spec", "example"]) == 0
    assert recorded == [([sys.executable, "-B", "-m", "quant_research.studio", "submit", "--spec", "example"], False)]
    assert not capsys.readouterr().out
    assert invoke("strategy", "new", expected=2)["error"] == "INVALID_ARGUMENTS"
    assert invoke("strategy", "release", expected=2)["error"] == "INVALID_STRATEGY_ID"
    assert (
        invoke("strategy", "release", "SP2_ALPHA_SC4_R1B_3M", "--root", dev, expected=2)["error"]
        == "STRATEGY_ON_HOLD"
    )
    monkeypatch.setattr(cli, "_has_research_module", lambda: False)
    assert (
        invoke("strategy", "release", "example_v1", "--root", dev, expected=2)["error"]
        == "RESEARCH_EXTRA_NOT_INSTALLED"
    )
    args = ["strategy", "list", "--root", dev]
    assert invoke(*args)["manifests"] == []
    file = dev / "state/manifests/active_manifests.json"
    file.parent.mkdir(exist_ok=True)
    file.write_text(
        json.dumps(
            {"primary_manifest": "x/one.json", "shadow_manifests": ["two.json"], "extra": TOKEN}
        )
    )
    before = file.stat().st_mtime_ns
    assert invoke(*args)["manifests"] == ["one.json", "two.json"]
    assert before == file.stat().st_mtime_ns


def test_first_boot_loopback_only(tmp_path, source, host, invoke, monkeypatch):
    root = tmp_path / "vps"
    invoke("install", "--profile", "vps", "--repo-src", source, "--root", root)
    original = host.runner

    def runner(args):
        if args[0] == "tailscale" and host.funnel == "missing":
            return subprocess.CompletedProcess(args, 0, "No serve config", "")
        return original(args)

    monkeypatch.setattr(host, "runner", runner)
    (source / "apps/quant_api/src/quant_api/app.py").write_text("# new version")
    for command in (
        ["up"],
        ["upgrade", "--target", source, "--skip-health"],
        ["rollback", "--skip-health"],
    ):
        args = [*command, "--root", root]
        host.funnel = "missing"
        invoke(*args, expected=2)
        host.funnel = "ON"
        assert invoke(*args, "--allow-loopback-only", expected=2)["error"] == "FUNNEL_NOT_VERIFIED"
        host.funnel = "missing"
        assert invoke(*args, "--allow-loopback-only")["loopback_only"]


def test_root_vps_permissions(tmp_path, source, invoke, monkeypatch):
    import pwd

    from quant_runtime import layout, ops

    root = tmp_path / "vps"
    invoke("install", "--profile", "vps", "--repo-src", source, "--root", root)
    instance = layout.Layout.load(str(root))
    monkeypatch.setattr(layout, "VPS", root)
    monkeypatch.setattr(layout.Layout, "load", lambda *args, **kwargs: instance)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: types.SimpleNamespace(pw_uid=41, pw_gid=42))
    owners = {}
    monkeypatch.setattr(os, "chown", lambda path, uid, gid, **kw: owners.update({path: (uid, gid)}))
    (instance.config / "pilot.env").unlink()
    ops.install(instance, str(source), None, False)
    instance.save()
    assert owners[instance.config] == (0, 42)
    assert stat.S_IMODE(instance.config.stat().st_mode) == 0o750
    assert owners[instance.run] == (41, 42)
    assert stat.S_IMODE(instance.run.stat().st_mode) == 0o700
    for file in (
        "etc/api.env",
        "etc/pilot.env",
        "etc/exchange.env",
        "release_state.json",
        "service.env",
    ):
        assert owners[root / file] == (41, 42)
        assert layout.regular(root / file, private=True)
    (root / "service.env").chmod(0o644)
    with pytest.raises(layout.OpsError):
        release.service_env(instance)
