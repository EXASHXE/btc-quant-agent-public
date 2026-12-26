"""Service control for systemd or a local Linux workbench."""

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .layout import MODES, UNITS, Layout, OpsError, env_values, regular, write
from .release import PROJECTS, service_env

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)


def _args(layout: Layout, index: int) -> list[str]:
    module = ("quant_api.app", "quant_api.pilot1_feed")[index]
    args = [
        layout.python,
        "-B",
        "-P",
        "-m",
        module,
        "--state-root",
        str(layout.state),
        "--trade-mode",
        layout.mode,
    ]
    if index:
        return [*args, "--loop", "--catchup-mode", "bounded_chunked", "--feed-version", "auto"]
    if layout.mode == "SIMULATION":
        args.append("--pilot-observer")
    return [
        *args,
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
        "--require-auth",
        "--api-token-env",
        "QUANT_API_TOKEN",
        "--build-pin",
        layout.current,
    ]


def _pidfile(layout: Layout, index: int) -> Path:
    return layout.run / ("pilot.pid" if index else "api.pid")


def _identity(pid: int) -> tuple[str, list[str]]:
    proc = Path("/proc") / str(pid)
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    argv = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
    return start, argv


def _tracked(layout: Layout, index: int, *, stop: bool = False) -> bool:
    path = _pidfile(layout, index)
    if not regular(path, private=True):
        return False
    record = json.loads(path.read_text())
    pid = record["pid"]
    if type(pid) is not int or pid <= 1:
        raise OpsError("INVALID_PID")
    try:
        # Bind the signal to the exact process even if the PID gets recycled.
        fd = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY)
        try:
            started, argv = _identity(pid)
            if started == record["start"] and argv == _args(layout, index):
                if not stop:
                    return True
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                deadline = time.monotonic() + 10
                while _identity(pid) == (started, argv):
                    if time.monotonic() >= deadline:
                        raise OpsError("STOP_TIMEOUT")
                    time.sleep(0.05)
        finally:
            os.close(fd)
    except (FileNotFoundError, ProcessLookupError):
        pass
    if stop:
        path.unlink(missing_ok=True)
    return False


def states(layout: Layout, runner: Runner) -> dict[str, str]:
    result = {}
    for index, unit in enumerate(UNITS):
        if layout.profile == "dev":
            state = "active" if _tracked(layout, index) else "inactive"
        else:
            try:
                value = runner(["systemctl", "is-active", unit]).stdout.strip()
                state = (
                    value if value in ("active", "inactive", "failed", "activating") else "unknown"
                )
            except (OSError, subprocess.SubprocessError):
                state = "unknown"
        result[unit] = state
    return result


def verify_units(layout: Layout, runner: Runner) -> None:
    """Avoid controlling another installation or the legacy simulation-only units."""
    if layout.profile != "vps":
        return
    for unit in UNITS:
        cmd = ["systemctl", "show", "--property=WorkingDirectory", "--value", unit]
        result = runner(cmd)
        if result.returncode or result.stdout.strip() != str(layout.root / "current"):
            raise OpsError("SYSTEMD_UNIT_NOT_LOADED")


def stop(layout: Layout, runner: Runner) -> None:
    if layout.profile == "vps":
        if runner(["systemctl", "stop", *UNITS]).returncode:
            raise OpsError("SYSTEMCTL_STOP_FAILED")
    else:
        for index in (0, 1):
            _tracked(layout, index, stop=True)


def _launch(layout: Layout, index: int, token: str) -> None:
    release = layout.release(layout.current)
    env = {
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(str(release / p / "src") for p in PROJECTS),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if not index:
        env["QUANT_API_TOKEN"] = token
    proc = subprocess.Popen(
        _args(layout, index),
        cwd=release,
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        umask=0o077,
    )
    try:
        started, _ = _identity(proc.pid)
        time.sleep(0.2)
        if proc.poll() is not None:
            raise OpsError("HELPER_START_FAILED")
        write(_pidfile(layout, index), json.dumps({"pid": proc.pid, "start": started}))
    except Exception:
        proc.terminate()
        proc.wait(timeout=10)
        raise


def start(layout: Layout, runner: Runner) -> None:
    if layout.mode not in MODES or os.getenv("TRADE_MODE", "DISABLED") not in MODES:
        raise OpsError("UNSAFE_TRADE_MODE")
    api = env_values(layout.config / "api.env")
    for values in (
        api,
        env_values(layout.config / "pilot.env"),
        env_values(layout.config / "exchange.env"),
    ):
        if values.get("TRADE_MODE", "DISABLED") not in MODES:
            raise OpsError("UNSAFE_TRADE_MODE")
    token = api.get("QUANT_API_TOKEN", "")
    if not token or token.startswith("REPLACE_") or any(c.isspace() for c in token):
        raise OpsError("INVALID_API_TOKEN")
    simulation = layout.mode == "SIMULATION"
    if layout.profile == "vps":
        service_env(layout)
        if not simulation and runner(["systemctl", "stop", UNITS[1]]).returncode:
            raise OpsError("PILOT_STOP_FAILED")
        if runner(["systemctl", "restart", *(UNITS if simulation else UNITS[:1])]).returncode:
            raise OpsError("SYSTEMCTL_START_FAILED")
    else:
        try:
            for index in (1, 0) if simulation else (0,):
                if not _tracked(layout, index):
                    _launch(layout, index, token)
        except Exception:
            stop(layout, runner)
            raise
