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

VERSION = "1.0.0rc3"
SCHEMA = "QUANT_S5_UNIFIED_RELEASE_V1"
PACKAGES = {
    "quant_transport": ((), None),
    "quant_core": (("quant-transport",), "quant"),
    "quant_agent_bridge": (("quant-core", "quant-transport"), "quant-bridge"),
    "quant_research": (("quant-core",), "quant-research"),
}
RUNTIME_PACKAGES = {
    "quant_transport": PACKAGES["quant_transport"],
    "quant_core": PACKAGES["quant_core"],
    "quant_agent_bridge": PACKAGES["quant_agent_bridge"],
    "quant_runtime": ((), None),
}
DISTRIBUTION_SET_VERSION = 3
V15_CORE_PROFILE = "V15_CORE_4PKG_SINGLE_HEAD"
SOURCE = {
    "g1c": "c484d3746fc6cb747e60bec014174207f576a22d",
    "g1": "fc8fb53a06f23cbb756c84f169d78f44166f8e84",
    "import": "737be725a1da15e5055701e8e2a71878ef3b26ce",
    "ux_bridge": "6f2d2ed89aa2d88075b6afbbfad5f0a2d5cf73dc",
    "s9_source": "1ad3d9a189863037a8036c7d2a35ac9999ac8594",
}
HERMES = "packages/quant_agent_bridge/hermes_assets/"
RADAR = "infrastructure/s6-radar/"
RADAR_SCRIPTS = ("run_radar", "radar_approval", "preflight_radar", "cadence_policy", "run_guardian", "bootstrap_daily_use")
RADAR_ASSETS = tuple(RADAR + name + ".py" for name in RADAR_SCRIPTS)
RELAY_GATEWAY_FILES = ("run_feishu_gateway.py", "relay_common.py", "sandbox_canary.py")
ASSETS = (
    *(HERMES + name for name in (
        "SOUL.md", "local_install.py", "local_upgrade.py", "memories/MEMORY.md", "memories/USER.md",
        "plugins/quant-s5/__init__.py", "plugins/quant-s5/plugin.yaml", "skills/quant/SKILL.md",
    )),
    *(RADAR + name for name in (
        "cadence_policy.py", "owner-approved.example.json", "preflight_radar.py",
        "quant-s6-radar.service.in", "quant-s6-radar.timer.in", "run_radar.py",
    )),
)
G2_BASE = "69bd108be79dfbf51566efb6211d85f09c5356f1"
G25_BASE = "20b265133e0f53160dd7729d06af458e3cc30aa3"
V13_BASE = "a26b1b7105bf86413a376cf3b7bee1d252baab4c"
V13_INPUTS = (
    "dc19a9f385d674f5a7148ff330878e4171ce6ed8",
    "a3c536217220179da48af17eb79860b575925cb8",
    "f0561a5a676df6721bcd61b0a14a8c34b99a82db",
)
V13_PROFILE = "V13_MULTI_HORIZON_ADVISORY"
G2_FROZEN_BASE = "a795203a"
G2_FROZEN_PATHS = (
    *(f"packages/quant_core/src/quant_core/{name}.py" for name in (
        "engine_v1", "model", "monitoring_contracts", "risk_v1", "strategy_b2_adapter", "strategy_v1",
    )),
    "packages/quant_transport/src/quant_transport/clock.py",
)
G2_ASSETS = ASSETS + tuple(RADAR + name for name in (
    "run_guardian.py", "quant-s6-guardian.service.in",
    "quant-s6-guardian.timer.in", "quant-s6-radar-hermes.conf.in",
    "g2-market.example.json", "g2-guardian.example.json", "g2-feishu-ingress.example.json",
    "g2-layer2-readonly-approval.example.json",
))
FROZEN = {
    "packages/quant_core/src/quant_core/cli.py": "c6a7d090a72763c8d713d478a203d9d5045b769c92cbab45c840f5f55e5cf022",
    HERMES + "plugins/quant-s5/__init__.py": "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef",
}
WRITE_SET = {
    *(f"packages/{package}/{name}" for package in PACKAGES
      for name in ("pyproject.toml", f"src/{package}/__init__.py")),
    HERMES + "local_upgrade.py", HERMES + "plugins/quant-s5/plugin.yaml",
    "scripts/qa/generate_release_manifest.py",
    *("tests/phase02/" + name for name in (
        "test_s6_dependencies.py", "test_s5_release_upgrade.py", "test_s5_runtime_probe.py",
        "test_release_manifest_generation.py",
    )),
}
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
    deps, command = (PACKAGES | RUNTIME_PACKAGES)[package]
    name = package.replace("_", "-")
    dist = f"{package}-{version}.dist-info/"
    requires = [f"{dep}=={version}" for dep in deps]
    extras = {"test": ["pytest>=8,<10"]} if package == "quant_research" else {}
    scripts = {command: f"{package}.cli:main"} if command else {}
    _require(
        project["name"] == name and project["version"] == version and project["requires-python"] == ">=3.11"
        and project.get("dependencies", []) == requires and project.get("optional-dependencies", {}) == extras
        and project.get("scripts", {}) == scripts, f"source package identity mismatch: {package}",
    )
    headers = BytesHeaderParser().parsebytes(contents[dist + "METADATA"])
    requirements = [re.sub(r"\s+", "", value) for value in headers.get_all("Requires-Dist", [])]
    optional = ["pytest<10,>=8;extra=='test'"] if extras else []
    if extras:
        requirements = [value.replace('extra=="test"', "extra=='test'") for value in requirements]
    _require(not headers.defects and headers.get_all("Name") == [name]
             and headers.get_all("Version") == [version] and headers.get_all("Requires-Python") == [">=3.11"]
             and requirements == requires + optional and headers.get_all("Provides-Extra", []) == list(extras),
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
    _, command = (PACKAGES | RUNTIME_PACKAGES)[package]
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
        "release_version": "1.3.0",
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
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])

    def resolve(reference):
        return git("rev-parse", "--verify", reference).decode().strip()

    def delta(old, new):
        return git("diff", "--no-renames", "--name-only", old, new, "--").decode().splitlines()

    def blob(ref, path):
        return git("cat-file", "blob", f"{ref}:{path}")

    _require(re.fullmatch(r"[0-9a-f]{40}", commit) and resolve(commit + "^{commit}") == commit,
             "full candidate commit required")
    lineage = {}
    for key, parent in (("g1c", "g1"), ("g1", "import"), ("import", "ux_bridge")):
        child = SOURCE[key]
        _require(git("show", "-s", "--format=%P", child).decode().strip() == SOURCE[parent], "accepted ancestry mismatch")
        lineage[key] = delta(SOURCE[parent], child)
    _require(git("show", "-s", "--format=%P", commit).decode().strip() == SOURCE["g1c"],
             "candidate parent mismatch")
    paths = delta(SOURCE["g1c"], commit)
    _require(set(paths) == WRITE_SET and len(lineage["import"]) == 9, "release write set mismatch")
    imported = {}
    for path in lineage["import"]:
        identity = resolve(f"{SOURCE['import']}:{path}")
        _require(identity == resolve(f"{SOURCE['s9_source']}:{path}"), "S9 source blob mismatch")
        imported[path] = {"blob": identity, "sha256": _digest(blob(SOURCE["import"], path))}
    assets = {name: _digest(blob(commit, name)) for name in ASSETS}
    _require(all(_digest(blob(commit, path)) == pin for path, pin in FROZEN.items()), "accepted frozen bytes mismatch")
    descriptor = blob(commit, HERMES + "plugins/quant-s5/plugin.yaml")
    _require(re.findall(rb"(?m)^version: (.*)$", descriptor) == [b'"1.0.0rc3"'], "plugin version mismatch")
    wheel_names = {p: f"{p}-{VERSION}-py3-none-any.whl" for p in PACKAGES}
    _require(wheel_dir.is_dir() and {p.name for p in wheel_dir.iterdir()} == set(wheel_names.values()),
             "expected exactly four RC3 wheels")
    sites = list((venv / "lib").glob("python*/site-packages"))
    _require(len(sites) == 1 and sites[0].resolve(strict=True) == sites[0], "exact installed site required")
    site = sites[0]
    expected_dists = {f"{p}-{VERSION}.dist-info" for p in PACKAGES}
    _require(_distributions(site) == expected_dists, "unexpected installed distribution identity")
    wheels, receipts, python_payloads, source_pins = {}, {}, {}, {}
    for package, name in wheel_names.items():
        prefix = f"packages/{package}/src/"
        files = git("ls-tree", "-r", "-z", "--name-only", commit, prefix).decode().strip("\0").split("\0")
        _require(all(_canonical(path) and path.startswith(prefix + package + "/") for path in files),
                 "unexpected package source path")
        sources = {path.removeprefix(prefix): blob(commit, path) for path in files}
        _require(re.findall(rb'(?m)^__version__ = "(.*)"$', sources[package + "/__init__.py"])
                 == [VERSION.encode()], "incorrect package import version")
        project_path = f"packages/{package}/pyproject.toml"
        project = blob(commit, project_path)
        source_pins[package] = {project_path: _digest(project)} | {
            prefix + path: _digest(raw) for path, raw in sources.items()
        }
        wheels[name], receipts[name] = verify_wheel(
            wheel_dir / name, package, sources, tomllib.loads(project.decode())["project"], site, venv,
        )
        python_payloads.update(wheels[name]["payload_sha256"])
    return {
        "schema": SCHEMA, "release_version": VERSION, "head": commit, "commit": commit,
        "parent": SOURCE["g1c"], "tree": resolve(commit + "^{tree}"),
        "source_archive_sha256": _digest(git("archive", "--format=tar", commit)),
        "accepted_lineage": SOURCE, "accepted_path_deltas": lineage, "s9_import_blobs": imported,
        "tracked_delta_sha256": {path: _digest(blob(commit, path)) for path in paths},
        "frozen_source_sha256": FROZEN, "managed_assets": assets, "package_source_sha256": source_pins,
        "wheels": wheels, "python_payloads": python_payloads,
    }, receipts


def generate_g2(repo, commit, wheel_dir, venv, *, g25=False, v13=False, runtime_foundation=False):
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])

    def blob(path):
        return git("cat-file", "blob", f"{commit}:{path}")

    base = G25_BASE if g25 else G2_BASE
    profile = "G25_DAILY_USE_UX" if g25 else "G2_NATIVE_DAILY_USE"
    assets = G2_ASSETS + (RADAR + "bootstrap_daily_use.py",) if g25 else G2_ASSETS
    _require(re.fullmatch(r"[0-9a-f]{40}", commit) and git("rev-parse", f"{commit}^{{commit}}").strip().decode() == commit,
             "full candidate commit required")
    if runtime_foundation:
        _require(git("rev-parse", "HEAD").strip().decode() == commit, "single-HEAD release requires HEAD")
        profile, assets = V15_CORE_PROFILE, RADAR_ASSETS
    elif v13:
        base, profile = V13_BASE, V13_PROFILE
        assets = G2_ASSETS + (RADAR + "bootstrap_daily_use.py",)
        for reference in (base, *V13_INPUTS):
            git("merge-base", "--is-ancestor", reference, commit)
    else:
        _require(git("show", "-s", "--format=%P", commit).strip().decode() == base,
                 "candidate parent mismatch")
    _require(not git("diff", G2_FROZEN_BASE, commit, "--", *G2_FROZEN_PATHS),
             "G2 frozen path changed")
    sites = list((venv / "lib").glob("python*/site-packages"))
    _require(len(sites) == 1 and sites[0].resolve(strict=True) == sites[0], "exact installed site required")
    packages = RUNTIME_PACKAGES if runtime_foundation else PACKAGES
    projects = {
        package: tomllib.loads(blob(f"packages/{package}/pyproject.toml").decode())["project"]
        for package in packages
    }
    version = projects["quant_core"]["version"]
    _require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+|rc[0-9]+)?", version), "G2 version invalid")
    if v13 or runtime_foundation:
        _require(version == "1.3.0", "v1.3 version mismatch")
    names = {package: f"{package}-{version}-py3-none-any.whl" for package in packages}
    _require({entry.name for entry in wheel_dir.iterdir()} == set(names.values()),
             f"expected exactly {len(packages)} release wheels")
    _require(_distributions(sites[0]) == {f"{package}-{version}.dist-info" for package in packages},
             "unexpected installed distribution identity")
    wheels, receipts, payloads = {}, {}, {}
    for package, name in names.items():
        prefix = f"packages/{package}/src/"
        tracked = git("ls-tree", "-r", "-z", "--name-only", commit, prefix).decode().strip("\0").split("\0")
        _require(all(_canonical(path) and path.startswith(prefix + package + "/") for path in tracked),
                 "unexpected G2 package source path")
        sources = {path.removeprefix(prefix): blob(path) for path in tracked}
        _require(re.findall(rb'(?m)^__version__ = "(.*)"$', sources[package + "/__init__.py"]) == [version.encode()],
                 "G2 package import version mismatch")
        wheels[name], receipts[name] = verify_wheel(
            wheel_dir / name, package, sources, projects[package], sites[0], venv, version=version,
        )
        payloads.update(wheels[name]["payload_sha256"])
    if runtime_foundation:
        return single_head_manifest(
            commit, git("rev-parse", "HEAD^{tree}").decode().strip(),
            {path: _digest(blob(path)) for path in assets}, wheels, payloads,
        ), receipts
    return {
        "schema": SCHEMA, "release_profile": profile, "release_version": version,
        "head": commit,
        **({"source_baseline": base, "integrated_inputs": list(V13_INPUTS),
            "rollback_baseline": base, "rollback_release": "1.1.0.dev0",
            "advisory": "DEFAULT_OFF", "s9": "DEFAULT_OFF", "trade": "DISABLED",
            "research": "BAR_MODELED_REPLAY", "holdout": "LOCKED"} if v13 else {
                "parent": base, "rollback_release": VERSION,
            }),
        "tree": git("rev-parse", f"{commit}^{{tree}}").strip().decode(),
        "frozen_source_sha256": {path: _digest(blob(path)) for path in G2_FROZEN_PATHS},
        "managed_assets": {path: _digest(blob(path)) for path in assets},
        "python_payloads": payloads, "wheels": wheels,
    }, receipts


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    for name in ("repo", "wheel-dir", "venv", "manifest"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--install-receipt", type=Path)
    parser.add_argument("--verify", action="store_true")
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--g2", action="store_true")
    profile.add_argument("--g25", action="store_true")
    profile.add_argument("--v13", action="store_true")
    profile.add_argument("--runtime-foundation", action="store_true", help="Generate a four-package Core Base manifest")
    args = parser.parse_args(argv)
    inputs = (args.repo.resolve(), args.commit, args.wheel_dir.absolute(), args.venv.absolute())
    if args.g2 or args.g25 or args.v13 or args.runtime_foundation:
        document, receipts = generate_g2(
            *inputs, g25=args.g25, v13=args.v13, runtime_foundation=args.runtime_foundation,
        )
    else:
        document, receipts = generate(*inputs)
    raw = canonical_json(document)
    checksums = args.manifest.with_name("WHEEL_SHA256SUMS")
    sums = wheel_sha256sums(document["wheels"]) if args.runtime_foundation else None
    if sums is not None:
        _require(args.manifest.resolve() != checksums.resolve(), "manifest and checksum paths must differ")
    if args.verify:
        actual = _file(args.manifest.absolute())
        json.loads(actual, object_pairs_hook=_unique)
        _require(actual == raw, "manifest bytes differ from verified artifacts")
        if sums is not None:
            _require(_file(checksums.absolute()) == sums, "wheel checksums differ from verified artifacts")
    else:
        if sums is not None:
            _require(not os.path.lexists(checksums), "wheel checksum output already exists")
        with args.manifest.open("xb") as stream:
            stream.write(raw)
        if sums is not None:
            with checksums.open("xb") as stream:
                stream.write(sums)
    if args.install_receipt:
        with args.install_receipt.open("xb") as stream:
            stream.write(canonical_json({"manifest_sha256": _digest(raw), "installed_wheels": receipts}))
    print(_digest(raw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
