"""Verify a committed release build and emit its canonical manifest."""

import argparse
import csv
import io
import json
import os
import re
import stat
import subprocess
import tomllib
from base64 import urlsafe_b64encode
from configparser import ConfigParser
from email.parser import BytesHeaderParser
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

VERSION = "1.3.0"
SCHEMA = "QUANT_S5_UNIFIED_RELEASE_V1"
PACKAGES = {
    "quant_transport": ((), None),
    "quant_core": (("quant-transport",), "quant"),
    "quant_agent_bridge": (("quant-core", "quant-transport"), "quant-bridge"),
    "quant_runtime": ((), None),
}
DISTRIBUTION_SET_VERSION = 3
V15_CORE_PROFILE = "V15_CORE_4PKG_SINGLE_HEAD"
RADAR = "infrastructure/s6-radar/"
RADAR_SCRIPTS = ("run_radar", "radar_approval", "preflight_radar", "cadence_policy", "run_guardian", "bootstrap_daily_use")
RADAR_ASSETS = tuple(RADAR + name + ".py" for name in RADAR_SCRIPTS)
RELAY_GATEWAY_FILES = ("run_feishu_gateway.py", "relay_common.py", "README.md")
INSTALLER_FILES = ("INSTALLER", "RECORD", "REQUESTED", "direct_url.json")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _digest(raw):
    return sha256(raw).hexdigest()


def _canonical(path):
    return (not set(path.split("/")) & {"", ".", ".."}
            and all(32 <= ord(char) < 127 and char not in "\\:" for char in path))


def _file(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path,
             f"invalid file identity: {path}")
    return path.read_bytes()


def _records(raw):
    rows = {}
    for row in csv.reader(io.StringIO(raw.decode(), newline=""), strict=True):
        _require(len(row) == 3 and row[0] not in rows, "invalid or duplicate RECORD row")
        rows[row[0]] = tuple(row[1:])
    return rows


def _verify_row(raw, row):
    expected = "sha256=" + urlsafe_b64encode(sha256(raw).digest()).rstrip(b"=").decode()
    _require(row == (expected, str(len(raw))), "RECORD hash or size mismatch")


def _distributions(site):
    candidates = set()
    for entry in site.iterdir():
        match = re.fullmatch(r"(.+)\.(?:dist|egg)[-_]info", entry.name, flags=re.IGNORECASE)
        if match:
            name = re.sub(r"[-_.]+", "-", match[1]).lower()
            if name.startswith("quant-"):
                candidates.add(entry.name)
    return candidates


def _metadata(package, project, contents, version):
    deps, command = PACKAGES[package]
    name = package.replace("_", "-")
    dist = f"{package}-{version}.dist-info/"
    requires = [f"{dep}=={version}" for dep in deps]
    scripts = {command: f"{package}.cli:main"} if command else {}
    _require(
        project["name"] == name and project["version"] == version and project["requires-python"] == ">=3.11"
        and project.get("dependencies", []) == requires and not project.get("optional-dependencies")
        and project.get("scripts", {}) == scripts, f"source package identity mismatch: {package}",
    )
    headers = BytesHeaderParser().parsebytes(contents[dist + "METADATA"])
    requirements = [re.sub(r"\s+", "", value) for value in headers.get_all("Requires-Dist", [])]
    _require(not headers.defects and headers.get_all("Name") == [name]
             and headers.get_all("Version") == [version] and headers.get_all("Requires-Python") == [">=3.11"]
             and requirements == requires and not headers.get_all("Provides-Extra", []),
             f"invalid wheel METADATA: {package}")
    wheel = BytesHeaderParser().parsebytes(contents[dist + "WHEEL"])
    _require(not wheel.defects and wheel.get_all("Wheel-Version") == ["1.0"]
             and wheel.get_all("Root-Is-Purelib") == ["true"] and wheel.get_all("Tag") == ["py3-none-any"],
             f"invalid WHEEL metadata: {package}")
    _require(contents[dist + "top_level.txt"] == (package + "\n").encode(), "wheel top-level mismatch")
    if command:
        entry = ConfigParser(interpolation=None)
        entry.read_string(contents[dist + "entry_points.txt"].decode())
        _require(entry.sections() == ["console_scripts"] and not entry.defaults()
                 and dict(entry["console_scripts"]) == scripts, "wheel entrypoint mismatch")


def _installed_inventory(root):
    _require(root.is_dir() and root.resolve(strict=True) == root, f"invalid installed root: {root}")
    for entry in root.iterdir():
        if entry.is_symlink():
            raise ValueError(f"symlink in installed inventory: {entry}")
        if entry.is_dir():
            yield from _installed_inventory(entry)
        else:
            yield entry


def verify_wheel(wheel_path, package, sources, project, site, venv, *, version=VERSION):
    """Return stable wheel pins and separate path-specific installed RECORD evidence."""
    _, command = PACKAGES[package]
    root = f"{package}-{version}.dist-info"
    record = root + "/RECORD"
    generated = {root + "/" + filename for filename in INSTALLER_FILES}
    metadata = {root + "/" + name for name in ("METADATA", "WHEEL", "top_level.txt")}
    if command:
        metadata.add(root + "/entry_points.txt")
    wheel_raw = _file(wheel_path)
    with ZipFile(io.BytesIO(wheel_raw)) as wheel:
        entries = wheel.infolist()
        names = {entry.filename for entry in entries}
        _require(len(names) == len(entries) and names == sources.keys() | metadata | {record},
                 "missing, extra or duplicate ZIP members")
        _require(all(_canonical(entry.filename) and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
                     and not entry.is_dir() and entry.orig_filename == entry.filename for entry in entries),
                 "noncanonical or nonregular ZIP member")
        contents = {entry.filename: wheel.read(entry) for entry in entries}
    _require(all(contents[name] == raw for name, raw in sources.items()), "wheel source mismatch")
    _metadata(package, project, contents, version)
    packed = _records(contents[record])
    _require(packed.keys() == names and packed[record] == ("", ""), "incomplete ZIP RECORD")
    for name in names - {record}:
        _verify_row(contents[name], packed[name])
        _require(_file(site / name) == contents[name], f"installed payload mismatch: {name}")

    inventory = {path.relative_to(site).as_posix() for directory in (package, root)
                 for path in _installed_inventory(site / directory)}
    _require(inventory == (names - {record}) | generated, "incomplete or unexpected installed inventory")
    raw_record = _file(site / record)
    installed = _records(raw_record)
    launcher = venv / "bin" / command if command else None
    launcher_key = os.path.relpath(launcher, site) if launcher else None
    _require(installed.keys() == inventory | ({launcher_key} if launcher else set()) and installed[record] == ("", ""),
             "missing, extra or noncanonical installed RECORD paths")
    for name in installed.keys() - {record}:
        path = launcher if launcher and name == launcher_key else site / name
        raw = _file(path)
        _verify_row(raw, installed[name])
        if name == launcher_key:
            _require(raw.startswith(b"#!" + os.fsencode(venv / "bin/python") + b"\n")
                     and f"from {package}.cli import main".encode() in raw, "installed CLI launcher mismatch")
    direct = json.loads(_file(site / root / "direct_url.json"), object_pairs_hook=_unique)
    archive = direct.get("archive_info", {})
    expected_wheel_digest = _digest(wheel_raw)
    _require(direct.get("url") == wheel_path.as_uri()
             and archive.get("hash") == "sha256=" + expected_wheel_digest
             and archive.get("hashes") == {"sha256": expected_wheel_digest}, "installed wheel provenance mismatch")
    result = {"sha256": expected_wheel_digest, "zip_record_sha256": _digest(contents[record]),
              "zip_record_entries": len(packed),
              "payload_sha256": {name: _digest(contents[name]) for name in names - {record}}}
    receipt = {"venv": str(venv), "site": str(site), "wheel_path": str(wheel_path),
               "installed_record_sha256": _digest(raw_record), "installed_record_entries": len(installed),
               "installer_generated_sha256": {name: _digest(_file(site / name)) for name in generated}}
    if launcher:
        receipt["launcher"] = {"path": str(launcher), "sha256": _digest(_file(launcher))}
    return result, receipt


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON fields")
    return result


def canonical_json(document):
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode()


def wheel_sha256sums(wheels):
    return "".join(f"{wheels[name]['sha256']}  {name}\n" for name in sorted(wheels)).encode("ascii")


def single_head_manifest(head, tree, assets, wheels, payloads):
    _require(set(assets) == set(RADAR_ASSETS), "single-HEAD managed radar assets differ")
    return {
        "schema": SCHEMA,
        "release_profile": V15_CORE_PROFILE,
        "release_version": VERSION,
        "distribution_set_version": DISTRIBUTION_SET_VERSION,
        "head": head,
        "tree": tree,
        "provenance": {"mode": "SINGLE_HEAD", "engineering_head": head,
                       "production_card_update": "disabled_by_default"},
        "trade": "DISABLED",
        "s9": "DEFAULT_OFF",
        "holdout": "LOCKED",
        "managed_assets": assets,
        "python_payloads": payloads,
        "wheels": wheels,
        "wheel_sha256sums_sha256": _digest(wheel_sha256sums(wheels)),
    }


def generate(repo, commit, wheel_dir, venv):
    """Verify the four wheels and installed venv against the repository HEAD."""
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])

    def blob(path):
        return git("cat-file", "blob", f"{commit}:{path}")

    _require(re.fullmatch(r"[0-9a-f]{40}", commit) and git("rev-parse", "HEAD").strip().decode() == commit,
             "single-HEAD release requires the full HEAD commit")
    sites = list((venv / "lib").glob("python*/site-packages"))
    _require(len(sites) == 1 and sites[0].resolve(strict=True) == sites[0], "exact installed site required")
    names = {package: f"{package}-{VERSION}-py3-none-any.whl" for package in PACKAGES}
    _require({entry.name for entry in wheel_dir.iterdir()} == set(names.values()),
             f"expected exactly {len(PACKAGES)} release wheels")
    _require(_distributions(sites[0]) == {f"{package}-{VERSION}.dist-info" for package in PACKAGES},
             "unexpected installed distribution identity")

    wheels, receipts, payloads = {}, {}, {}
    for package, name in names.items():
        prefix = f"packages/{package}/src/"
        tracked = git("ls-tree", "-r", "-z", "--name-only", commit, prefix).decode().strip("\0").split("\0")
        _require(all(_canonical(path) and path.startswith(prefix + package + "/") for path in tracked),
                 "unexpected package source path")
        sources = {path.removeprefix(prefix): blob(path) for path in tracked}
        project = tomllib.loads(blob(f"packages/{package}/pyproject.toml").decode())["project"]
        _require(re.findall(rb'(?m)^__version__ = "(.*)"$', sources[package + "/__init__.py"]) == [VERSION.encode()],
                 "package import version mismatch")
        wheels[name], receipts[name] = verify_wheel(wheel_dir / name, package, sources, project, sites[0], venv)
        payloads.update(wheels[name]["payload_sha256"])
    return single_head_manifest(
        commit, git("rev-parse", f"{commit}^{{tree}}").decode().strip(),
        {path: _digest(blob(path)) for path in RADAR_ASSETS}, wheels, payloads,
    ), receipts


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    for name in ("repo", "wheel-dir", "venv", "manifest"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--install-receipt", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--runtime-foundation", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    document, receipts = generate(args.repo.resolve(), args.commit, args.wheel_dir.absolute(), args.venv.absolute())
    raw = canonical_json(document)
    checksums = args.manifest.with_name("WHEEL_SHA256SUMS")
    sums = wheel_sha256sums(document["wheels"])
    _require(args.manifest.resolve() != checksums.resolve(), "manifest and checksum paths must differ")
    if args.verify:
        actual = _file(args.manifest.absolute())
        json.loads(actual, object_pairs_hook=_unique)
        _require(actual == raw, "manifest bytes differ from verified artifacts")
        _require(_file(checksums.absolute()) == sums, "wheel checksums differ from verified artifacts")
    else:
        _require(not os.path.lexists(checksums), "wheel checksum output already exists")
        with args.manifest.open("xb") as stream:
            stream.write(raw)
        with checksums.open("xb") as stream:
            stream.write(sums)
    if args.install_receipt:
        with args.install_receipt.open("xb") as stream:
            stream.write(canonical_json({"manifest_sha256": _digest(raw), "installed_wheels": receipts}))
    print(_digest(raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
