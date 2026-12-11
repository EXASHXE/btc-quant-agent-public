"""Install or roll back the S5 assets on the Owner's local WSL host."""

import argparse
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from email.parser import BytesParser
from hashlib import sha256
from importlib.metadata import distributions
from io import StringIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

ASSETS = Path(__file__).resolve().parent
QA = ASSETS.parents[2] / "artifacts/s5"
HERMES = Path("/root/.hermes")
STATE = Path("/root/.quant-v080")
PLUGIN = HERMES / "plugins/quant-s5"


class InstallError(Exception):
    pass


def file_hash(path):
    with path.open("rb") as source:
        return sha256(source.read()).hexdigest()


def snapshot(path):
    if path.is_symlink():
        target = os.readlink(path)
        return {"link": target, "sha256": sha256(os.fsencode(target)).hexdigest()}
    if path.is_dir():
        files = {str(item.relative_to(path)): file_hash(item) for item in sorted(path.rglob("*"))
                 if item.is_file() and "__pycache__" not in item.parts}
        return {"files": files, "sha256": sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}
    if path.is_file():
        return {"sha256": file_hash(path), "mode": oct(stat.S_IMODE(path.stat().st_mode))}
    if path.exists():
        raise InstallError("Unexpected file type")
    return None


def copy(source, destination):
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)


def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def config_bytes(config):
    from ruamel.yaml import YAML

    yaml = YAML()
    yaml.preserve_quotes = True
    source = yaml.load(config)
    source["memory"]["memory_char_limit"] = 4000
    source["memory"]["user_char_limit"] = 2000
    plugins = source["plugins"]
    if "quant-s5" in (plugins.get("disabled") or ()):
        raise InstallError("quant-s5 is explicitly disabled")
    if "quant-s5" not in plugins["enabled"]:
        plugins["enabled"].append("quant-s5")
    output = StringIO()
    yaml.dump(source, output)
    check = YAML(typ="safe").load(config)
    check["memory"].update(memory_char_limit=4000, user_char_limit=2000)
    if "quant-s5" not in check["plugins"]["enabled"]:
        check["plugins"]["enabled"].append("quant-s5")
    if YAML(typ="safe").load(output.getvalue()) != check:
        raise InstallError("Unrelated YAML values changed")
    return output.getvalue().encode()


def require_offline_qa(qa):
    if (qa / "pytest.xml").is_file():
        suites = ElementTree.parse(qa / "pytest.xml").getroot().findall("testsuite")
        if (
            sum(int(suite.attrib["tests"]) for suite in suites) != 314
            or any(int(suite.attrib[key]) for suite in suites for key in ("errors", "failures", "skipped"))
            or (qa / "non-loopback-attempt.log").exists()
        ):
            raise InstallError("Unified offline QA gate failed")
    else:
        raise InstallError("Unified offline QA report is required")


def bridge_wheel_identity(wheel):
    if wheel.suffix != ".whl":
        raise InstallError("Expected a QUANT bridge wheel")
    with ZipFile(wheel) as archive:
        metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise InstallError("Wheel distribution metadata is ambiguous")
        dist_info, entry = metadata[0].split("/")
        info = BytesParser().parsebytes(archive.read(f"{dist_info}/{entry}"))
    version = info["Version"]
    if (
        info["Name"] != "quant-agent-bridge" or not version
        or dist_info != f"quant_agent_bridge-{version}.dist-info"
        or not wheel.name.startswith(f"quant_agent_bridge-{version}-")
    ):
        raise InstallError("Wheel filename and bridge distribution metadata disagree")
    return version, dist_info


def install_layout(venv, wheel):
    version, dist_info = bridge_wheel_identity(wheel)
    python = venv / "bin/python"
    purelib = Path(subprocess.check_output(
        [python, "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()).resolve()
    if not purelib.is_relative_to(venv.resolve()):
        raise InstallError("Expected the staged virtual environment's site-packages")
    installed = {}
    for item in distributions(path=[str(purelib)]):
        installed.setdefault(item.metadata["Name"], []).append(item.version)
    for name in ("quant-core", "quant-transport"):
        if installed.get(name) != [version]:
            raise InstallError(f"{name} must match bridge version {version}")
    links = {PLUGIN / "quant_lib" / name: purelib / name
             for name in ("quant_agent_bridge", "quant_core", "quant_transport")}
    installed_metadata = set(purelib.glob("quant_agent_bridge-*.dist-info"))
    if len(installed_metadata) > 1:
        raise InstallError("Multiple bridge versions are installed")
    bridge_metadata = sorted(installed_metadata | {purelib / dist_info})
    bridge_files = (venv / "bin/quant-bridge", purelib / "quant_agent_bridge", *bridge_metadata)
    return python, links, bridge_files


def persist_manifest(path, value):
    write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def checked_restore(manifest, *, verify_installed):
    entries = manifest["files"]
    for entry in entries:
        path = Path(entry["installed_path"])
        backup = Path(entry["backup_path"]) if entry["backup_path"] else None
        if verify_installed and snapshot(path) != entry["installed"]:
            raise InstallError(f"Installed item changed: {path}")
        if backup and (snapshot(backup) != entry["backup"] or entry["backup"] != entry["original"]):
            raise InstallError(f"Backup integrity check failed: {backup}")
    for entry in reversed(entries):
        path = Path(entry["installed_path"])
        backup = Path(entry["backup_path"]) if entry["backup_path"] else None
        if backup and backup.is_file():
            write(path, backup.read_bytes(), stat.S_IMODE(backup.stat().st_mode))
        else:
            remove(path)
            if backup:
                copy(backup, path)


def install(venv, wheel, manifest_path):
    qa = manifest_path.parent
    require_offline_qa(qa)
    if manifest_path.exists() or PLUGIN.exists():
        raise InstallError("S5 install already staged or plugin path occupied")
    if os.geteuid() != 0:
        raise InstallError("Install is scoped to the local root-operated Hermes")
    python, links, bridge_files = install_layout(venv, wheel)
    stamp = datetime.now(UTC).strftime("%H%M%S%fZ")
    suffix = f".bak-20261124-{stamp}"
    config = HERMES / "config.yaml"
    soul = HERMES / "SOUL.md"
    memory_names = ("USER.md", "MEMORY.md")
    targets = {soul: soul.read_bytes().rstrip() + b"\n\n" + (ASSETS / "SOUL.md").read_bytes(),
               config: config_bytes(config.read_text())}
    targets[HERMES / "skills/quant/SKILL.md"] = (ASSETS / "skills/quant/SKILL.md").read_bytes()
    for name in memory_names:
        destination = HERMES / "memories" / name
        seed = (ASSETS / "memories" / name).read_bytes()
        if destination.exists():
            previous = destination.read_bytes().rstrip()
            if previous:
                seed = previous + "\n§\n".encode() + seed
        targets[destination] = seed
    for name in ("plugin.yaml", "__init__.py"):
        targets[PLUGIN / name] = (ASSETS / "plugins/quant-s5" / name).read_bytes()
    db_hashes = {name: file_hash(STATE / f"{name}.sqlite")
                 for name in ("market_evidence", "decision", "bridge_outbox")}
    manifest = {"status": "prepared", "wheel": {"path": str(wheel), "sha256": file_hash(wheel)},
                "gateway_restart_performed": False, "db_sha256_before_install": db_hashes, "files": []}
    for path in (*bridge_files, *targets, *links):
        original = snapshot(path)
        if original and (path.is_symlink() or path in links):
            raise InstallError(f"Unexpected managed symlink: {path}")
        backup = None
        backup_snapshot = None
        if original:
            backup = (qa / "venv-backups" / path.name if path in bridge_files else path).with_name(path.name + suffix)
            if backup.exists():
                raise InstallError(f"Backup already exists: {backup}")
            backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy(path, backup)
            backup_snapshot = snapshot(backup)
            if backup_snapshot != original:
                raise InstallError(f"Backup verification failed: {backup}")
        manifest["files"].append({"original_path": str(path), "backup_path": str(backup) if backup else None,
                                  "installed_path": str(path), "original": original, "backup": backup_snapshot})
    persist_manifest(manifest_path, manifest)
    try:
        subprocess.run([python, "-I", "-B", "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-index", "--no-deps", "--force-reinstall", "--no-compile", wheel], check=True)
        for path, contents in targets.items():
            write(path, contents)
        for path, target in links.items():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.symlink_to(target, target_is_directory=True)
        after = {name: file_hash(STATE / f"{name}.sqlite") for name in db_hashes}
        if after != db_hashes:
            raise InstallError("An operator database digest changed")
        for entry in manifest["files"]:
            entry["installed"] = snapshot(Path(entry["installed_path"]))
        manifest.update(status="installed", db_sha256_after_install=after)
        persist_manifest(manifest_path, manifest)
    except BaseException:
        checked_restore(manifest, verify_installed=False)
        manifest["status"] = "rolled_back_after_install_failure"
        persist_manifest(manifest_path, manifest)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("install", "check-rollback", "rollback"))
    parser.add_argument("--qa-dir", type=Path, default=QA)
    parser.add_argument("--venv", type=Path)
    parser.add_argument("--wheel", type=Path)
    args = parser.parse_args()
    manifest_path = args.qa_dir.resolve() / "HERMES_ROLLBACK_MANIFEST.json"
    if args.operation == "install":
        if args.venv is None or args.wheel is None:
            parser.error("install requires --venv and --wheel")
        install(args.venv.resolve(), args.wheel.resolve(), manifest_path)
    else:
        manifest = json.loads(manifest_path.read_text())
        if manifest["status"] != "installed":
            raise InstallError("No active S5 install recorded")
        if args.operation == "rollback":
            checked_restore(manifest, verify_installed=True)
            manifest["status"] = "rolled_back"
            persist_manifest(manifest_path, manifest)
        else:
            for entry in manifest["files"]:
                if snapshot(Path(entry["installed_path"])) != entry["installed"]:
                    raise InstallError(f"Installed item changed: {entry['installed_path']}")
                if entry["backup_path"] and snapshot(Path(entry["backup_path"])) != entry["backup"]:
                    raise InstallError(f"Backup changed: {entry['backup_path']}")
    print(manifest_path)


if __name__ == "__main__":
    try:
        main()
    except InstallError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        logging.basicConfig(format="%(message)s")
        logging.getLogger(__name__).exception("S5 local operation failed: %s", type(exc).__name__, exc_info=False)
        sys.exit(1)
