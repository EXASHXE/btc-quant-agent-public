"""Read-only Hermes gateway release and in-process startup proof checker."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
from time import time_ns
from typing import Callable

PACKAGES = ("quant_agent_bridge", "quant_core", "quant_transport")
DISTS = ("quant-agent-bridge", "quant-core", "quant-transport")
YAML_VERSION_RE = re.compile(r'^\s*version:\s*"?([^"\n#]+?)"?\s*$', re.MULTILINE)
META_VERSION_RE = re.compile(r"^Version:\s*(.+?)\s*$", re.MULTILINE)


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _find_site_packages(venv_dir: Path) -> Path | None:
    candidates = sorted((venv_dir / "lib").glob("python*/site-packages"))
    for item in candidates:
        if item.is_dir():
            return item
    return None


def _parse_proc_start_epoch(pid: int, proc_root: Path = Path("/proc")) -> float | None:
    stat_file = proc_root / str(pid) / "stat"
    global_stat = proc_root / "stat"
    if not stat_file.is_file() or not global_stat.is_file():
        return None
    stat_text = stat_file.read_text(encoding="utf-8", errors="replace")
    rparen = stat_text.rfind(")")
    if rparen == -1:
        return None
    fields = stat_text[rparen + 2 :].split()
    # Field 22 in /proc/<pid>/stat is index 19 after comm (field 2).
    if len(fields) <= 19:
        return None
    starttime_ticks = int(fields[19])

    btime = None
    for line in global_stat.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("btime "):
            btime = int(line.split()[1])
            break
    if btime is None:
        return None
    clk_tck = os.sysconf("SC_CLK_TCK")
    return btime + (starttime_ticks / clk_tck)


def _epoch_to_utc(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _read_dist_versions(site_packages: Path) -> tuple[dict[str, str | None], float | None]:
    versions: dict[str, str | None] = {}
    newest_mtime = None
    for dist_name, pkg_name in zip(DISTS, PACKAGES, strict=True):
        dist_prefix = dist_name.replace("-", "_")
        matches = sorted(site_packages.glob(f"{dist_prefix}-*.dist-info/METADATA"))
        if len(matches) == 1:
            meta_file = matches[0]
            m = META_VERSION_RE.search(meta_file.read_text(encoding="utf-8", errors="replace"))
            versions[dist_name] = m.group(1).strip() if m else None
            mtime = meta_file.stat().st_mtime
            newest_mtime = mtime if newest_mtime is None else max(newest_mtime, mtime)
        elif len(matches) > 1:
            versions[dist_name] = "MULTIPLE_VERSIONS"
        else:
            versions[dist_name] = None

        init_py = site_packages / pkg_name / "__init__.py"
        if init_py.is_file():
            mtime = init_py.stat().st_mtime
            newest_mtime = mtime if newest_mtime is None else max(newest_mtime, mtime)
    return versions, newest_mtime


def _check_pyc_headers(site_packages: Path) -> dict[str, object]:
    results: dict[str, object] = {}
    for pkg in PACKAGES:
        init_py = site_packages / pkg / "__init__.py"
        pycache = site_packages / pkg / "__pycache__"
        if not init_py.is_file() or not pycache.is_dir():
            continue
        pycs = sorted(
            p for p in pycache.glob("__init__.cpython-*.pyc") if "cpython-312" not in p.name
        )
        if not pycs:
            continue
        pyc = pycs[-1]
        hdr = pyc.read_bytes()[:16]
        if len(hdr) < 16:
            results[pkg] = {"pyc": pyc.name, "matches_current_py": None, "reason": "short_header"}
            continue
        _magic, bitfield, src_mtime, src_size = struct.unpack("<4sIII", hdr)
        st = init_py.stat()
        if bitfield == 0:
            matches = (
                src_mtime == (int(st.st_mtime) & 0xFFFFFFFF)
                and src_size == (st.st_size & 0xFFFFFFFF)
            )
            results[pkg] = {
                "pyc": pyc.name,
                "pyc_mtime": int(pyc.stat().st_mtime),
                "pyc_source_size": src_size,
                "current_py_size": st.st_size,
                "matches_current_py": matches,
            }
        else:
            results[pkg] = {
                "pyc": pyc.name,
                "hash_based": True,
                "matches_current_py": None,
            }
    return results


def _read_plugin_yaml_version(plugin_dir: Path) -> str | None:
    yaml_path = plugin_dir / "plugin.yaml"
    if not yaml_path.is_file():
        return None
    text = yaml_path.read_text(encoding="utf-8", errors="replace")
    m = YAML_VERSION_RE.search(text)
    return m.group(1).strip() if m else None


def _check_symlinks(plugin_dir: Path, site_packages: Path | None) -> tuple[bool, dict[str, dict[str, object]]]:
    details: dict[str, dict[str, object]] = {}
    all_ok = True
    for pkg in PACKAGES:
        link_path = plugin_dir / "quant_lib" / pkg
        if not link_path.is_symlink():
            all_ok = False
            details[pkg] = {"is_symlink": False, "matches_venv": False}
            continue
        raw_target = os.readlink(link_path)
        resolved = link_path.resolve()
        expected = (site_packages / pkg).resolve() if site_packages is not None else None
        matches = expected is not None and resolved == expected and resolved.is_dir()
        if not matches:
            all_ok = False
        details[pkg] = {
            "is_symlink": True,
            "target": raw_target,
            "resolved": str(resolved),
            "matches_venv": matches,
        }
    return all_ok, details


PROBE_PREFIX = "QUANT_S5_RUNTIME_PROBE_V2 "
PROBE_CHALLENGE = Path("/run/quant-s5-runtime-probe/challenge.json")
RELEASE_MANIFEST = Path("/etc/quant-s6-radar/RELEASE_MANIFEST.json")
PLUGIN_ASSET = "packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
DIGEST_RE = re.compile(r"[a-f0-9]{64}")
RELEASE_STATUS = {"1.0.0rc2": "RC2_RUNTIME_CONFIRMED", "1.0.0rc3": "RC3_RUNTIME_CONFIRMED"}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("DUPLICATE_PROBE_FIELDS")
    return obj


def _probe_file(path, *, private, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit
            or before.st_uid != os.geteuid() or before.st_mode & 0o022
            or private and stat.S_IMODE(before.st_mode) != 0o600
        ):
            raise ValueError("PROBE_FILE_PERMISSIONS")
        raw = stream.read(limit + 1)
        if len(raw) != before.st_size or os.fstat(stream.fileno()).st_ctime_ns != before.st_ctime_ns:
            raise ValueError("PROBE_FILE_CHANGED")
    return raw


def _journal_entries(runner, service, pid, issued_ms):
    completed = runner([
        "journalctl", "--system", "--no-pager", "--output=json", "--lines=64",
        "--since=@" + str(issued_ms // 1000), f"_SYSTEMD_UNIT={service}",
        f"_PID={pid}", "_TRANSPORT=journal",
    ])
    if completed.returncode != 0 or len(completed.stdout) > 1_048_576:
        raise ValueError("PROBE_JOURNAL_UNAVAILABLE")
    for line in completed.stdout.splitlines():
        yield json.loads(line, object_pairs_hook=_unique)


def _verify_rc3_payloads(site, pins):
    metadata = {package: f"{package}-1.0.0rc3.dist-info" for package in (*PACKAGES, "quant_research")}
    roots = set(metadata) | set(metadata.values())
    candidates = set()
    for child in site.iterdir():
        alias = re.split(r"\.(?:dist|egg)[-_]info$", child.name, flags=re.IGNORECASE)
        if len(alias) == 2:
            identity = re.sub(r"[-_.]+", "-", alias[0]).lower()
            if any(identity == name or identity.startswith(name + "-") for name in (*DISTS, "quant-research")):
                candidates.add(child.name)
    if candidates != set(metadata.values()) or type(pins) is not dict:
        raise ValueError("PROBE_DISTRIBUTION_CANDIDATES")
    for name, pin in pins.items():
        parts = name.split("/")
        if (len(parts) < 2 or parts[0] not in roots or set(parts) & {"", ".", ".."}
                or any(not 32 <= ord(char) < 127 or char in "\\:" for char in name)
                or not isinstance(pin, str) or not DIGEST_RE.fullmatch(pin)):
            raise ValueError("PROBE_INSTALLED_PIN")
        path = site / name
        if path.resolve(strict=True) != path:
            raise ValueError("PROBE_INSTALLED_PATH")
        raw = _probe_file(path, private=False, limit=1_048_576)
        if sha256(raw).hexdigest() != pin:
            raise ValueError("PROBE_INSTALLED_DIGEST")
        if name == parts[0] + "/METADATA" and parts[0] in metadata.values():
            message = BytesHeaderParser().parsebytes(raw)
            package = parts[0].removesuffix("-1.0.0rc3.dist-info")
            if (message.defects or message.get_all("Name") != [package.replace("_", "-")]
                    or message.get_all("Version") != ["1.0.0rc3"]):
                raise ValueError("PROBE_INSTALLED_METADATA")
    if not all(f"{p}/__init__.py" in pins and f"{dist}/METADATA" in pins for p, dist in metadata.items()):
        raise ValueError("PROBE_INSTALLED_PINS_REQUIRED")


def _evaluate_runtime_probe(
    *, journal_runner, service, pid, proc_root, started, site, plugin_dir,
    challenge_path, manifest_path, now_ms, expected_version,
):
    unverified = {"verified_in_process": False, "reason": "NATIVE_STARTUP_PROOF_MISSING"}
    if pid <= 0 or started is None or site is None or expected_version not in RELEASE_STATUS:
        return False, unverified
    try:
        parent = challenge_path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or stat.S_IMODE(parent.st_mode) != 0o700):
            return False, unverified
        request = json.loads(_probe_file(challenge_path, private=True, limit=1024), object_pairs_hook=_unique)
        if type(request) is not dict or set(request) != {"nonce", "issued_ms", "expires_ms", "manifest_sha256"}:
            return False, unverified
        issued, expires = request["issued_ms"], request["expires_ms"]
        if (
            type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= 600_000
            or not issued <= now_ms < expires or not issued - 1000 <= int(started * 1000) <= now_ms
            or any(not isinstance(request[key], str) or not DIGEST_RE.fullmatch(request[key])
                   for key in ("nonce", "manifest_sha256"))
        ):
            return False, unverified

        raw = _probe_file(manifest_path, private=False, limit=1_048_576)
        if sha256(raw).hexdigest() != request["manifest_sha256"]:
            return False, unverified
        release = json.loads(raw, object_pairs_hook=_unique)
        if release.get("release_version", "1.0.0rc2") != expected_version:
            return False, unverified
        pins = release["python_payloads"]
        resolved = site.resolve(strict=True)
        if expected_version == "1.0.0rc3":
            if site != resolved or release.get("schema") != "QUANT_S5_UNIFIED_RELEASE_V1":
                return False, unverified
            _verify_rc3_payloads(site, pins)
        site = resolved
        plugin = plugin_dir / "__init__.py"
        if sha256(_probe_file(plugin, private=False, limit=1_048_576)).hexdigest() != release["managed_assets"][PLUGIN_ASSET]:
            return False, unverified

        proc = proc_root / str(pid)
        ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = (proc_root / "sys/kernel/random/boot_id").read_text().strip().replace("-", "")
        if (proc / "cgroup").read_text().splitlines() != [f"0::/system.slice/{service}"]:
            return False, unverified
        matches = []
        for record in _journal_entries(journal_runner, service, pid, issued):
            message = record.get("MESSAGE")
            if not isinstance(message, str) or not message.startswith(PROBE_PREFIX):
                continue
            evidence = json.loads(message.removeprefix(PROBE_PREFIX), object_pairs_hook=_unique)
            if evidence.get("nonce") == request["nonce"]:
                matches.append((record, evidence))
        if len(matches) != 1:
            return False, unverified
        record, evidence = matches[0]
        stamp = int(record["__REALTIME_TIMESTAMP"]) // 1000
        if (
            record.get("_TRANSPORT") != "journal" or record.get("_SYSTEMD_UNIT") != service
            or record.get("_PID") != str(pid) or record.get("_BOOT_ID") != boot
            or not issued <= stamp <= now_ms or stamp < int(started * 1000) - 1000
            or set(evidence) != {"schema", "pid", "start_ticks", "nonce", "manifest_sha256", "modules"}
            or evidence["schema"] != "quant-s5-runtime-probe-v2" or evidence["pid"] != pid
            or evidence["start_ticks"] != ticks or evidence["manifest_sha256"] != request["manifest_sha256"]
        ):
            return False, unverified
        modules = evidence["modules"]
        required = {*PACKAGES, "quant_agent_bridge.facade", "quant_agent_bridge.stage8_facade",
                    "quant_core.model", "quant_transport.routes"}
        if type(modules) is not dict or not required <= modules.keys() or len(modules) > 128:
            return False, unverified
        for name, identity in modules.items():
            if not re.fullmatch(r"[a-z_][a-z_0-9]*(?:\.[a-z_][a-z_0-9]*)*", name) or name.split(".")[0] not in PACKAGES:
                return False, unverified
            path = Path(identity["origin"])
            relative = path.relative_to(site).as_posix()
            module = name.replace(".", "/")
            if (set(identity) != {"origin", "sha256"} or identity["origin"] != str(path)
                    or relative not in {module + ".py", module + "/__init__.py"}
                    or path.resolve(strict=True) != path or pins.get(relative) != identity["sha256"]
                    or sha256(_probe_file(path, private=False, limit=1_048_576)).hexdigest() != identity["sha256"]):
                return False, unverified

        research_pins = {name: digest for name, digest in pins.items()
                         if name.startswith("quant_research/") or name.startswith("quant_research-" + expected_version + ".dist-info/")}
        if not any(name.endswith(".dist-info/METADATA") for name in research_pins) or not research_pins:
            return False, unverified
        for name, digest in research_pins.items():
            path = site / name
            if path.resolve(strict=True) != path or not path.is_relative_to(site):
                return False, unverified
            if sha256(_probe_file(path, private=False, limit=1_048_576)).hexdigest() != digest:
                return False, unverified
        return True, {"verified_in_process": True, "pid": pid, "start_ticks": ticks,
                      "manifest_sha256": request["manifest_sha256"], "loaded_modules": modules,
                      "research": {"state": "INSTALLED_IDENTITY_VERIFIED", "payload_files": len(research_pins)}}
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError):
        return False, unverified


def inspect_hermes_rc2(
    *,
    service: str = "hermes-gateway.service",
    venv_dir: Path = Path("/root/.quant-v080-venv"),
    plugin_dir: Path = Path("/root/.hermes/plugins/quant-s5"),
    expected_version: str = "1.0.0rc2",
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    proc_root: Path = Path("/proc"),
    journal_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    challenge_path: Path | None = None,
    release_manifest: Path = RELEASE_MANIFEST,
    now_ms: int | None = None,
) -> dict[str, object]:
    """Inspect the gateway process and on-disk release without restarting the service."""
    exec_runner = _default_runner if runner is None else runner
    site_packages = _find_site_packages(venv_dir)
    on_disk_versions, venv_updated_epoch = (
        _read_dist_versions(site_packages) if site_packages is not None else ({d: None for d in DISTS}, None)
    )
    symlinks_ok, symlink_details = _check_symlinks(plugin_dir, site_packages)
    plugin_yaml_version = _read_plugin_yaml_version(plugin_dir)
    pyc_checks = _check_pyc_headers(site_packages) if site_packages is not None else {}

    proc = exec_runner([
        "systemctl",
        "show",
        service,
        "--property=MainPID,ActiveState,SubState,ExecMainStartTimestamp",
    ])
    props: dict[str, str] = {}
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, val = line.split("=", 1)
                props[key.strip()] = val.strip()

    active_state = props.get("ActiveState", "UNKNOWN")
    sub_state = props.get("SubState", "UNKNOWN")
    try:
        main_pid = int(props.get("MainPID", "0") or "0")
    except ValueError:
        main_pid = 0
    proc_started_epoch = _parse_proc_start_epoch(main_pid, proc_root=proc_root) if main_pid > 0 else None
    try:
        executable = os.readlink(proc_root / str(main_pid) / "exe") if main_pid > 0 else None
    except OSError:
        executable = None

    on_disk_expected = all(on_disk_versions.get(d) == expected_version for d in DISTS)
    stale_pyc = any(
        isinstance(info, dict) and info.get("matches_current_py") is False
        for info in pyc_checks.values()
    )
    started_before_upgrade = (
        proc_started_epoch is not None
        and venv_updated_epoch is not None
        and proc_started_epoch < venv_updated_epoch
    )
    probe_valid, probe_evidence = False, {"verified_in_process": False}
    if challenge_path is not None and active_state == "active" and not started_before_upgrade:
        probe_valid, probe_evidence = _evaluate_runtime_probe(
            journal_runner=journal_runner or _default_runner, service=service, pid=main_pid,
            proc_root=proc_root, started=proc_started_epoch, site=site_packages, plugin_dir=plugin_dir,
            challenge_path=challenge_path, manifest_path=release_manifest,
            now_ms=time_ns() // 1_000_000 if now_ms is None else now_ms, expected_version=expected_version,
        )
        if probe_valid:
            reply = exec_runner(["systemctl", "show", service, "--property=MainPID,ActiveState"])
            latest = dict(line.split("=", 1) for line in reply.stdout.splitlines() if "=" in line)
            probe_valid = (reply.returncode == 0 and latest.get("MainPID") == str(main_pid)
                           and latest.get("ActiveState") == "active"
                           and _parse_proc_start_epoch(main_pid, proc_root=proc_root) == proc_started_epoch)
            if not probe_valid:
                probe_evidence = {"verified_in_process": False, "reason": "MAIN_PID_CHANGED"}

    advisories: list[str] = []
    if plugin_yaml_version is not None and plugin_yaml_version != expected_version:
        advisories.append(
            f"plugin_metadata_lagging: {plugin_dir / 'plugin.yaml'} reports version={plugin_yaml_version!r} "
            f"(expected {expected_version!r}); Python module loading uses quant_lib symlinks."
        )

    confirmed = False
    if expected_version not in RELEASE_STATUS:
        status = "UNSUPPORTED_RELEASE_VERSION"
        restart_required = False
        reason = f"Unsupported release version {expected_version!r}."
    elif not on_disk_expected:
        status = "NON_RC2_ON_DISK" if expected_version == "1.0.0rc2" else "NON_RC3_ON_DISK"
        restart_required = False
        release_label = "RC2 version" if expected_version == "1.0.0rc2" else expected_version
        reason = f"On-disk venv distributions do not match expected {release_label}."
    elif not symlinks_ok:
        status = "SYMLINK_MISMATCH"
        restart_required = False
        reason = "One or more quant_lib symlinks are missing or do not resolve into the expected venv."
    elif proc.returncode != 0 or active_state != "active" or main_pid <= 0:
        status = "SERVICE_INACTIVE"
        restart_required = False
        reason = f"Service {service} is not active with a running MainPID."
    elif started_before_upgrade or (stale_pyc and not probe_valid):
        status = "STALE_PRE_RC2_RISK" if expected_version == "1.0.0rc2" else "STALE_PRE_RC3_RISK"
        restart_required = True
        reason = (
            "Gateway process started before venv update or pre-upgrade PYC bytecode mismatch detected; "
            "an Owner-approved gateway restart is required."
        )
    elif proc_started_epoch is None or venv_updated_epoch is None:
        status = "RUNTIME_UNVERIFIED"
        restart_required = False
        reason = (
            "Missing process start or venv update timestamp; on-disk checks do not prove "
            "in-process Python imports."
        )
    elif probe_valid:
        status = RELEASE_STATUS[expected_version]
        confirmed = True
        restart_required = False
        reason = f"Verified in-process runtime probe confirmed {expected_version} modules for MainPID={main_pid}."
    else:
        status = "RUNTIME_UNVERIFIED"
        restart_required = False
        release_label = "RC2" if expected_version == "1.0.0rc2" else expected_version
        reason = (
            f"On-disk {release_label} metadata, quant_lib symlinks, process start timestamp, and PYC headers "
            "show no stale risk, but read-only filesystem/process heuristics do not prove "
            "in-process Python imports."
        )

    return {
        "status": status,
        "reason": reason,
        "rc2_runtime_confirmed": confirmed and expected_version == "1.0.0rc2",
        "runtime_confirmed": confirmed,
        "restart_required": restart_required,
        "in_process_evidence": probe_evidence,
        "service": {
            "unit": service,
            "active_state": active_state,
            "sub_state": sub_state,
            "main_pid": main_pid,
            "process_executable": executable,
            "exec_main_start_timestamp": props.get("ExecMainStartTimestamp"),
            "process_started_epoch": proc_started_epoch,
            "process_started_utc": _epoch_to_utc(proc_started_epoch),
        },
        "venv": {
            "path": str(venv_dir),
            "site_packages": str(site_packages) if site_packages is not None else None,
            "expected_version": expected_version,
            "on_disk_versions": on_disk_versions,
            "venv_updated_epoch": venv_updated_epoch,
            "venv_updated_utc": _epoch_to_utc(venv_updated_epoch),
        },
        "plugin": {
            "dir": str(plugin_dir),
            "plugin_yaml_version": plugin_yaml_version,
            "symlinks_ok": symlinks_ok,
            "quant_lib": symlink_details,
            "hermes_pyc_checks": pyc_checks,
        },
        "advisories": advisories,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_hermes_rc2.py",
        description="Read-only check whether hermes-gateway.service has loaded the expected QUANT release",
        allow_abbrev=False,
    )
    parser.add_argument("--service", default="hermes-gateway.service")
    parser.add_argument("--venv", type=Path, default=Path("/root/.quant-v080-venv"))
    parser.add_argument("--plugin-dir", type=Path, default=Path("/root/.hermes/plugins/quant-s5"))
    parser.add_argument("--expected-version", default="1.0.0rc2")
    parser.add_argument("--verify-startup-proof", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = inspect_hermes_rc2(
        service=args.service,
        venv_dir=args.venv,
        plugin_dir=args.plugin_dir,
        expected_version=args.expected_version,
        challenge_path=PROBE_CHALLENGE if args.verify_startup_proof else None,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if (report["runtime_confirmed"] is True and report["status"] == RELEASE_STATUS.get(args.expected_version)
                 and report["in_process_evidence"]["verified_in_process"] is True) else 2


if __name__ == "__main__":
    raise SystemExit(main())
