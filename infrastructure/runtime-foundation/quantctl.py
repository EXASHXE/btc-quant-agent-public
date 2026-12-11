#!/usr/bin/python3
"""Manage locally sealed QUANT releases without touching persistent runtime state."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

APP = Path("/opt/quant")
CONFIG = Path("/etc/quant/lifecycle.json")
BUNDLES = Path("/var/cache/quant/bundles")
SYSTEMD = Path("/etc/systemd/system")
UNITS = (
    "quant-s6-radar-refresh.path",
    "quant-s6-radar.timer",
    "quant-s6-guardian.timer",
    "quant-feishu-unified-ingress.service",
    "quant-s6-guardian.service",
    "quant-s6-radar.service",
)
INGRESS = "quant-feishu-unified-ingress.service"
SOCKET = Path("/run/quant/sockets/feishu-callback.sock")


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", *args], check=check)


@contextmanager
def locked():
    with (CONFIG.parent / ".lifecycle.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def release_id(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", name):
        raise ValueError("Invalid release identifier")
    return name


def settings():
    config = json.loads(CONFIG.read_text())
    release_id(config["release"])
    for key in ("enabled", "running"):
        if not isinstance(config[key], list) or set(config[key]) - set(UNITS):
            raise ValueError(f"Invalid lifecycle {key} units")
    return config


def save_settings(config):
    temporary = CONFIG.with_suffix(".new")
    temporary.write_text(json.dumps(config, indent=2) + "\n")
    temporary.replace(CONFIG)


def current():
    path = APP / "current"
    if not path.is_symlink():
        if path.exists():
            raise ValueError("Expected a managed current symlink")
        return None
    target = path.resolve(strict=True)
    if target.parent != APP / "releases":
        raise ValueError("Current release is outside the release directory")
    return target


def switch(target):
    temporary = APP / ".current.new"
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target.relative_to(APP), target_is_directory=True)
    temporary.replace(APP / "current")


def verify_bundle(root):
    if root.resolve(strict=True) != root:
        raise ValueError("Bundle must use its canonical path")
    inventory = root / "SHA256SUMS"
    files = set()
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Bundle contains an unsupported filesystem entry")
        if path.is_file() and path != inventory:
            files.add(path.relative_to(root).as_posix())
    expected = {}
    for line in inventory.read_text().splitlines():
        digest, name = line.split("  ", 1)
        if name in expected or name not in files or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid bundle checksum inventory")
        expected[name] = digest
    if expected.keys() != files:
        raise ValueError("Incomplete bundle checksum inventory")
    for name, digest in expected.items():
        with (root / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Bundle checksum drift for {name}")
    if {p.name for p in (root / "units").iterdir()} != set(UNITS):
        raise ValueError("Unexpected bundle systemd units")
    ingress_unit = root / "units/quant-feishu-unified-ingress.service"
    commands = [shlex.split(line.removeprefix("ExecStart=")) for line in ingress_unit.read_text().splitlines()
                if line.startswith("ExecStart=")]
    if len(commands) != 1:
        raise ValueError("Unexpected Feishu gateway command")
    _, _, script, *_ = commands[0]
    entrypoint = Path(script).relative_to(APP / "current")
    if ("app" / entrypoint).as_posix() not in files:
        raise ValueError("Feishu gateway command has no matching bundle asset")


def prepare(name):
    bundle = BUNDLES / release_id(name)
    verify_bundle(bundle)
    target = APP / "releases" / name
    if target.exists() or target.is_symlink():
        raise ValueError("Release directory already exists")
    target.mkdir(parents=True, mode=0o700)
    try:
        shutil.copytree(bundle / "app", target, dirs_exist_ok=True)
        shutil.copytree(bundle / "units", target / "units")
        venv = target / "venv"
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        wheels = sorted((bundle / "wheels").glob("*.whl"))
        subprocess.run([venv / "bin/python", "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-index", "--no-deps", "--no-compile", *wheels], check=True)
        subprocess.run([venv / "bin/python", "-m", "pip", "check",
                        "--disable-pip-version-check"], check=True)
    except BaseException:
        shutil.rmtree(target)
        raise
    return target


def unit_files(target):
    for name in UNITS:
        destination = SYSTEMD / name
        if target is None:
            destination.unlink(missing_ok=True)
        else:
            temporary = destination.with_suffix(destination.suffix + ".new")
            shutil.copyfile(target / "units" / name, temporary)
            temporary.replace(destination)
    systemctl("daemon-reload")


def assert_units_owned(target):
    for name in UNITS:
        path = SYSTEMD / name
        if path.is_symlink() or (path.exists() and (
            target is None or path.read_bytes() != (target / "units" / name).read_bytes()
        )):
            raise ValueError(f"Existing unmanaged or modified unit {name}")


def ready(config):
    for name in config["running"]:
        systemctl("is-active", "--quiet", name)
    if INGRESS in config["running"] and not SOCKET.is_socket():
        raise ValueError("Ingress callback socket unavailable")


def runtime_binding_check():
    live = APP / "current"
    subprocess.run(
        [live / "venv/bin/python", "-I", "-B", "-c",
         ("from quant_runtime import RuntimePaths; from quant_core.cli import state_path; "
         "from quant_core.radar_runtime import radar_state_path; p=RuntimePaths.configured(); "
         "assert state_path()==p.operator and radar_state_path(state_path())==p.radar, "
         "'installed CLI runtime binding mismatch'")],
        env={**os.environ, "QUANT_RUNTIME_CONFIG": str(CONFIG.with_name("runtime.json"))},
        check=True, timeout=15,
    )


def radar_preflight():
    runtime_binding_check()
    live = APP / "current"
    report = subprocess.run(
        [live / "venv/bin/python", "-I", "-B", live / "radar/preflight_radar.py",
         "--expected-cadence", "15m-5m", "--timer-unit", SYSTEMD / "quant-s6-radar.timer",
         "--verify-systemd-timer", "--require-approval"],
        env={**os.environ, "QUANT_RUNTIME_CONFIG": str(CONFIG.with_name("runtime.json"))},
        capture_output=True, text=True, timeout=45, check=False,
    )
    if report.returncode:
        try:
            failed = [name for name, check in json.loads(report.stdout)["checks"].items()
                      if check["status"] != "PASS"]
        except (ValueError, KeyError):
            failed = []
        raise ValueError("Radar preflight failed" + (f" ({', '.join(failed)})" if failed else ""))
    print("Radar preflight passed", flush=True)


def start(config, *, preflight=False):
    if preflight and "quant-s6-radar.timer" in config["running"]:
        radar_preflight()
    if config["enabled"]:
        systemctl("enable", *config["enabled"])
    for name in config["running"]:
        systemctl("start", name)
        if name == INGRESS:
            for _ in range(60):
                if SOCKET.is_socket():
                    break
                systemctl("is-active", "--quiet", INGRESS)
                time.sleep(0.5)
    ready(config)


def activate(name, config):
    old = current()
    assert_units_owned(old)
    if old and old.name == name:
        start(config, preflight=True)
        return
    new = prepare(name)
    try:
        if old:
            systemctl("stop", *UNITS)
        unit_files(new)
        switch(new)
        start(config, preflight=True)
        save_settings({**config, "release": name})
    except BaseException:
        systemctl("stop", *UNITS, check=False)
        if old:
            switch(old)
            unit_files(old)
            start(config)
        else:
            if config["enabled"]:
                systemctl("disable", *config["enabled"], check=False)
            (APP / "current").unlink(missing_ok=True)
            unit_files(None)
        shutil.rmtree(new)
        raise
    if old:
        shutil.rmtree(old)


def uninstall(config):
    target = current()
    assert_units_owned(target)
    if target is None:
        return
    try:
        systemctl("stop", *UNITS)
        if config["enabled"]:
            systemctl("disable", *config["enabled"])
        unit_files(None)
    except BaseException:
        unit_files(target)
        start(config)
        raise
    (APP / "current").unlink()
    shutil.rmtree(target)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("install", "uninstall", "upgrade", "restart", "status", "doctor"))
    parser.add_argument("release", nargs="?")
    args = parser.parse_args()
    if (args.command == "upgrade") != (args.release is not None):
        parser.error("Only upgrade takes a release identifier")
    with locked():
        config = settings()
        if args.command == "status":
            target = current()
            print(f"QUANT {target.name if target else 'uninstalled'}", flush=True)
            systemctl("show", *UNITS, "-p", "Id,LoadState,ActiveState,UnitFileState")
        elif args.command == "doctor":
            target = current()
            verify_bundle(BUNDLES / config["release"])
            assert_units_owned(target)
            if target is None:
                raise ValueError("QUANT is uninstalled")
            subprocess.run([target / "venv/bin/python", "-I", "-m", "pip", "check",
                            "--disable-pip-version-check"], check=True)
            runtime_binding_check()
            ready(config)
            print(f"QUANT {target.name}: bundle, units, dependencies, runtime binding and services healthy")
        elif args.command == "restart":
            target = current()
            if target is None:
                raise ValueError("QUANT is uninstalled")
            assert_units_owned(target)
            systemctl("stop", *UNITS)
            start(config)
        elif args.command == "uninstall":
            uninstall(config)
            print("QUANT application and managed systemd units removed")
        else:
            activate(args.release or config["release"], config)
            print(f"QUANT {current().name} installed")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"quantctl: {exc}")
