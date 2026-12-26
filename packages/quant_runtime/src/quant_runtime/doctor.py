"""Read-only checks. Report fixed fields only, never remote bodies or command output."""

import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from .layout import ENVS, MODES, Layout, OpsError, directory, env_values, regular
from .pairing import LOOPBACK, bearer, request
from .release import INFRA, check_core
from .services import Runner, states

DATABASES = (
    "terminal/terminal_app.sqlite",
    "execution/trade_execution.sqlite",
    "operator/decision.sqlite",
    "operator/market_evidence.sqlite",
    "radar/radar_ops.sqlite",
    "radar/guardian_ticks.sqlite",
    "radar/prospective_scorecard.sqlite",
    "workspace/workspace_state.sqlite",
)


def _preflight(layout: Layout) -> dict:
    script = layout.release(layout.current) / INFRA / "preflight_vps_deploy.py"
    directory(str(script.parent))
    if not regular(script):
        raise OpsError("PREFLIGHT_MISSING")
    return runpy.run_path(str(script))


def funnel(layout: Layout, runner: Runner) -> str:
    try:
        result = runner(["tailscale", "serve", "status"])
        check = _preflight(layout)["check_tailscale_serve_status_text"]
        output = result.stdout + "\n" + (result.stderr or "")
        text = re.sub(r"(?i)\bfunnel\s*[:=]\s*", "Funnel ", output)
        outcome = check(text, expect_upstream="127.0.0.1:8765")
        if outcome.ok and not result.returncode and "127.0.0.1:8765" in result.stdout:
            return "OFF"
        if outcome.detail.get("reason") == "TAILSCALE_FUNNEL_ENABLED_OR_AMBIGUOUS":
            return "ON_OR_AMBIGUOUS"
    except (OSError, subprocess.SubprocessError):
        pass
    return "UNKNOWN"


def require_private(layout: Layout, runner: Runner, allow_loopback: bool) -> bool:
    if layout.profile != "vps":
        return False
    status = funnel(layout, runner)
    if status == "UNKNOWN" and allow_loopback:
        return True
    if status != "OFF":
        raise OpsError("FUNNEL_NOT_VERIFIED")
    return False


def _token(layout: Layout, url: str, name: str) -> str:
    token = bearer(name)
    if not token and name == "QUANT_API_TOKEN" and url == LOOPBACK:
        token = env_values(layout.config / "api.env").get(name, "")
    return token


def preflight(layout: Layout, url: str, name: str) -> int:
    script = _preflight(layout)

    def fetch(url, headers, timeout, read):
        status, body = script["_default_http_fetch"](url, headers, timeout, read)
        if url.endswith("/v1/health") and status == 200:
            health = script["_parse_json_object"](body)
            if (
                health.get("build_pin", None if layout.running else layout.current)
                != layout.current
            ):
                raise RuntimeError("STALE_RELEASE")
        return status, body

    try:
        result = script["run_preflight"](
            url,
            _token(layout, url, name),
            expected_trade_mode=layout.mode,
            skip_tailscale=True,
            timeout_sec=3,
            fetcher=fetch,
            loopback_url=LOOPBACK if urlsplit(url).hostname.endswith(".ts.net") else url,
        )
        return result["exit_code"]
    except (OSError, ValueError, HTTPException, OpsError):
        return 3


def status(layout: Layout, url: str, name: str, runner: Runner) -> dict:
    report = {
        "profile": layout.profile,
        "current": layout.current,
        "previous": layout.previous,
        "services": states(layout, runner),
        "funnel": funnel(layout, runner),
    }
    if report["funnel"] == "ON_OR_AMBIGUOUS":
        return report
    token = _token(layout, url, name)
    for endpoint in ("health", "ops"):
        try:
            code, data = request(f"{url}/v1/{endpoint}", token if endpoint == "ops" else "")
            summary = {"http_status": code}
            for key, allowed in (
                ("liveness", ("OK",)),
                ("trade_mode", MODES),
                ("auth_mode", ("BEARER_TOKEN",)),
                ("freshness_status", ("AVAILABLE", "STALE", "UNAVAILABLE")),
            ):
                if data.get(key) in allowed:
                    summary[key] = data[key]
            if endpoint == "health":
                summary["pin_matches"] = data.get("build_pin") == layout.current
            report[endpoint] = summary
        except (ValueError, OpsError, OSError, HTTPException):
            report[endpoint] = {"http_status": None}
    return report


def _sqlite(state: Path) -> bool:
    for name in DATABASES:
        path = state / name
        directory(str(path.parent))
        if not regular(path):
            continue
        # Immutable prevents even transient WAL/SHM creation. Inspect the on-disk
        # read/write versions first since immutable connections can mask WAL.
        with path.open("rb") as f:
            header = f.read(20)
        if header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01":
            return False
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                return False
            db.execute("PRAGMA schema_version").fetchone()
    return True


def diagnose(layout: Layout, url: str, name: str, runner: Runner, skip: bool) -> tuple[int, dict]:
    python = layout.python
    venv = layout.root / "venv"
    python_ok = sys.version_info >= (3, 12) and os.access(python, os.X_OK)
    if venv.exists():
        python_ok = python_ok and regular(venv / "pyvenv.cfg")
    core = check_core(layout.release(layout.current), python)
    permissions = {}
    exchange = {}
    for key in ENVS:
        try:
            values = env_values(layout.config / f"{key}.env")
            permissions[key] = True
            if key == "exchange":
                exchange = values
        except (OSError, OpsError, UnicodeError):
            permissions[key] = False
    mode = exchange.get("TRADE_MODE")
    configured = all(
        exchange.get(k) not in (None, "", "NOT_CONFIGURED")
        for k in ("TRADE_API_KEY", "TRADE_API_SECRET")
    )
    posture = {
        "credentials_configured": configured,
        "trade_mode": mode if mode in MODES else "UNSAFE",
        "j4_ready": False,
    }
    try:
        free = shutil.disk_usage(layout.state).free
        storage = free > 0 and _sqlite(layout.state)
    except (OSError, ValueError, sqlite3.Error, OpsError):
        free, storage = None, False
    tailscale = "SKIPPED" if skip else funnel(layout, runner)
    api = (
        preflight(layout, url, name) if permissions["api"] and tailscale != "ON_OR_AMBIGUOUS" else 2
    )
    failures = (
        (8, python_ok),
        (9, core),
        (10, all(permissions.values())),
        (11, mode in MODES),
        (12, storage),
        (6, tailscale in ("SKIPPED", "OFF")),
        (api, api == 0),
    )
    code = next((code for code, ok in failures if not ok), 0)
    return code, {
        "profile": layout.profile,
        "python": python_ok,
        "core": core,
        "env_permissions": permissions,
        "exchange": posture,
        "storage": storage,
        "disk_free_bytes": free,
        "funnel": tailscale,
        "preflight_exit": api,
    }
