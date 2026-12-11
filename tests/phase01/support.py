"""Offline test helpers. The package has no test transport override or bypass."""

import errno
import fcntl
import json
import os
import pty
import re
import select
import subprocess
import sys
import termios
import time
from hashlib import sha256
from pathlib import Path

from quant_transport.clock import SystemClock
from quant_transport.scope import M2_SHA256

TESTS = Path(__file__).resolve().parent
CLI = Path(sys.executable).with_name("quant")


def fresh_dir(parent, name):
    path = parent / name
    path.mkdir(mode=0o700)
    return path


def scope_document(cert, port=0, *, run_id="fixture-run", stage="S3_PLAN_A"):
    now = SystemClock().sample().wall_ms
    mode = "EXPLICIT_LOCAL_PROXY" if port else "DIRECT"
    return {
        "schema": "PERSONAL_SCOPE_V1", "live_permitted": True, "stage": stage, "run_id": run_id,
        "not_before_ms": now - 60_000, "expires_ms": now + 120_000,
        "transport_profile": {"mode": mode, "proxy_uri": f"http://127.0.0.1:{port}" if port else None},
        "ca_bundle_path": str(cert), "ca_bundle_sha256": sha256(cert.read_bytes()).hexdigest(),
        "owner_attested_m2_sha256": M2_SHA256,
        "funding_weight_policy": {
            "provenance": "OWNER_EMPIRICAL_CONSERVATIVE_CAP", "assumed_debit_d": 5,
            "official_evidence_sha256": None, "owner_policy_note": "Loopback cap fixture",
        },
        "budget": {
            "max_requests": 39, "max_weight": 240, "headroom_weight": 10,
            "rolling_60s": {"requests": 120, "weight": 600},
        },
    }


def write_scope(path, data, mode=0o600):
    with path.open("w") as f:
        os.fchmod(f.fileno(), mode)
        json.dump(data, f)
    return path


def cli(*args, env=None, ok=True):
    result = subprocess.run([str(CLI), *map(str, args)], input="", capture_output=True, text=True, env=env, timeout=30, check=False)
    if ok:
        assert result.returncode == 0, (result.stdout, result.stderr, result.returncode)
        return json.loads(result.stdout)
    assert result.returncode != 0, (result.stdout, result.stderr)
    return result.stderr


def setup_foreground_tty():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())


def via_pty(cmd, *, answer="exact", env=None):
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    launcher = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), *cmd]
    process = subprocess.Popen(launcher, stdin=slave, stdout=slave, stderr=slave, env=env)
    os.close(slave)
    buffer = bytearray()
    token = None
    deadline = time.monotonic() + 70
    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.1)[0]:
                if process.poll() is not None:
                    break
                continue
            try:
                block = os.read(master, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not block:
                break
            buffer.extend(block)
            match = re.search(rb"Type this confirmation token ([0-9a-f]{24})\r?\n", buffer)
            if token is None and match is not None:
                token = match[1]
                selected = token if answer == "exact" else b"incorrect"
                os.write(master, selected + b"\n")
        return process.wait(timeout=max(0.1, deadline - time.monotonic())), buffer.decode("utf-8"), token
    finally:
        os.close(master)
        if process.poll() is None:
            process.kill()
            process.wait()


if __name__ == "__main__":
    setup_foreground_tty()
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)
