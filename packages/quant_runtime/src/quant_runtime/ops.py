"""Serialized installation, service transitions and health-gated release switches."""

import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from . import doctor, release, services
from .layout import ENVS, MODES, UNITS, Layout, OpsError, directory, regular, write
from .paths import _open_directory, _overlap
from .services import Runner


@contextmanager
def locked(layout: Layout):
    import fcntl

    directory(str(layout.root), create=True)
    with _open_directory(layout.root) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        latest = Layout.load(str(layout.root), str(layout.state), layout.profile, install=True)
        if latest != layout:
            raise OpsError("INSTALLATION_CHANGED")
        yield


def _units(layout: Layout, source: Path) -> dict[str, str]:
    units = {}
    if any(not (c.isalnum() or c in "/._+-") for c in layout.python):
        raise OpsError("INVALID_PYTHON_PATH")
    for unit in UNITS:
        template = source / release.INFRA / unit
        if not regular(template):
            raise OpsError("UNIT_TEMPLATE_MISSING")
        body = template.read_text().split("[Unit]", 1)[1]
        body = (
            body.replace("/opt/quant/repo", str(layout.root / "current"))
            .replace("/opt/quant/venv/bin/python", layout.python)
            .replace("/var/lib/quant/state", str(layout.state))
            .replace("/etc/quant", str(layout.config))
            .replace("ExecStart=", f"EnvironmentFile={layout.root}/service.env\nExecStart=")
            .replace("--trade-mode SIMULATION", "--trade-mode ${QUANT_MODE}")
        )
        if unit == UNITS[0]:
            body = body.replace("SIMULATION + Mandatory Auth", "Mandatory Auth").replace(
                "--pilot-observer", "$QUANT_OBSERVER --build-pin ${QUANT_BUILD_PIN}"
            )
        else:
            body = body.replace(
                "ExecStart=", "ExecCondition=/usr/bin/test ${QUANT_MODE} = SIMULATION\nExecStart="
            )
        units[unit] = "[Unit]" + body
    return units


def _provision(layout: Layout) -> None:
    for path in (
        layout.config,
        layout.state,
        layout.run,
        layout.state / "terminal",
        layout.state / "manifests",
        layout.root / "releases",
    ):
        directory(str(path), create=True)
    for path in (layout.root, layout.root / "releases", layout.config):
        layout.align_owner(path, shared=True)
    if layout.state.parent == Path("/var/lib/quant"):
        layout.align_owner(layout.state.parent, shared=True)
    for path in (layout.state, layout.state / "terminal", layout.state / "manifests", layout.run):
        layout.align_owner(path)


def install(layout: Layout, src: str | None, systemd_dir: str | None, dry: bool) -> dict:
    source = directory(src or str(release.repository()))
    if (
        source == layout.root
        or layout.root.is_relative_to(source / "packages")
        or layout.root.is_relative_to(source / "apps")
    ):
        raise OpsError("SOURCE_OVERLAP")
    directory(str(source / release.INFRA / "env.example"))
    dest = directory(systemd_dir or str(layout.root / "systemd"))
    if any(
        _overlap(dest, p)
        for p in (layout.state, layout.config, layout.root / "releases", layout.run)
    ):
        raise OpsError("UNIT_DIRECTORY_OVERLAP")
    units = _units(layout, source)
    missing = []
    for name in ENVS:
        if not regular(layout.config / f"{name}.env", private=True):
            missing.append(name)
    plan = {
        "profile": layout.profile,
        "create_env": missing,
        "units": list(units),
        "systemd_dir": str(dest),
    }
    if dry:
        return dict(plan, preview=units, dry_run=True)
    with locked(layout):
        _provision(layout)
        if not layout.current:
            pin = release.stage(layout, str(source))
        for name in missing:
            example = source / release.INFRA / f"env.example/{name}.env.example"
            if not regular(example):
                raise OpsError("ENV_TEMPLATE_MISSING")
            text = example.read_text()
            if name == "api":
                placeholder = "QUANT_API_TOKEN=REPLACE_WITH_HIGH_ENTROPY_RANDOM_TOKEN"
                if text.count(placeholder) != 1:
                    raise OpsError("INVALID_API_TEMPLATE")
                text = text.replace(placeholder, "QUANT_API_TOKEN=" + secrets.token_urlsafe(32))
            write(layout.config / f"{name}.env", text, exclusive=True)
        for name in ENVS:
            layout.align_owner(layout.config / f"{name}.env", private=True)
        directory(str(dest), create=True)
        for unit, text in units.items():
            path = dest / unit
            if not regular(path) or path.read_text() != text:
                write(path, text)
                path.chmod(0o644)
        if not layout.current:
            layout = release.activate(layout, pin)
        else:
            layout.align_owner(layout.root / "release_state.json", private=True)
        release.service_env(layout)
    return dict(plan, current=layout.current)


def control(
    layout: Layout, up: bool, mode: str, dry: bool, runner: Runner, allow_loopback: bool = False
) -> dict:
    if up and (mode not in MODES or os.getenv("TRADE_MODE", "DISABLED") not in MODES):
        raise OpsError("UNSAFE_TRADE_MODE")
    loopback_only = False
    target = replace(layout, running=up, mode=mode if up else layout.mode)
    if not dry:
        with locked(layout):
            services.verify_units(layout, runner)
            if up:
                loopback_only = doctor.require_private(layout, runner, allow_loopback)
                if layout.running and layout.mode != mode:
                    services.stop(layout, runner)
                services.start(target, runner)
            else:
                services.stop(layout, runner)
            target.save()
    return {
        "loopback_only": loopback_only,
        "profile": layout.profile,
        "running": up,
        "trade_mode": target.mode,
        "dry_run": dry,
    }


def switch(
    layout: Layout,
    target: str | None,
    url: str,
    skip: bool,
    dry: bool,
    runner: Runner,
    allow_loopback: bool = False,
) -> tuple[int, dict]:
    if target is None and not layout.previous:
        raise OpsError("NO_PREVIOUS_RELEASE")
    if dry:
        if target is not None:
            release.resolve_target(target)
        return 0, {
            "current": layout.current,
            "previous": layout.previous,
            "dry_run": True,
            "health_gate": not skip,
            "restart": layout.running,
        }
    with locked(layout):
        loopback_only = doctor.require_private(layout, runner, allow_loopback)
        if loopback_only and url != doctor.LOOPBACK:
            raise OpsError("LOOPBACK_URL_REQUIRED")
        pin = release.stage(layout, target) if target is not None else layout.previous
        if target is None and not release.check_core(layout.release(pin), layout.python):
            raise OpsError("CORE_INCOMPATIBLE")
        if layout.running:
            services.verify_units(layout, runner)
        new = layout
        code = 3
        try:
            if layout.running:
                services.stop(layout, runner)
            new = release.activate(layout, pin)
            release.service_env(new)
            if new.running:
                services.start(new, runner)
            if not skip:
                for attempt in range(6 if new.running else 1):
                    if attempt:
                        time.sleep(0.5)
                    code = doctor.preflight(new, url, "QUANT_API_TOKEN")
                    if code != 3:
                        break
                if code:
                    raise OpsError("PREFLIGHT_FAILED")
        except Exception:  # noqa: BLE001 - restore both pointers on every failed gate
            try:
                if new.running and new != layout:
                    services.stop(new, runner)
            finally:
                release.restore(layout)
                release.service_env(layout)
                if layout.running:
                    services.start(layout, runner)
            return code, {
                "error": "RELEASE_GATE_FAILED",
                "rolled_back": True,
                "loopback_only": loopback_only,
                "current": layout.current,
                "previous": layout.previous,
            }
    return 0, {
        "loopback_only": loopback_only,
        "current": new.current,
        "previous": new.previous,
        "health_checked": not skip,
    }
