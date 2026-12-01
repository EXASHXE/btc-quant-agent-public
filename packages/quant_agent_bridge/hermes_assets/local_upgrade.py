"""Plan and authorize transactions over the five managed Hermes assets."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
import subprocess
import tempfile
from time import monotonic_ns

MANAGED = {
    "plugins/quant-s5/__init__.py": False,
    "plugins/quant-s5/plugin.yaml": False,
    "skills/quant/SKILL.md": False,
    "SOUL.md": True,
    "memories/MEMORY.md": True,
}
ASSET_PREFIX = "packages/quant_agent_bridge/hermes_assets/"
LIMIT = 1_048_576
SCRATCH = {Path("/tmp"), Path("/var/tmp")}
MARKER = ".s5-fixture"
MARKER_BYTES = b"QUANT_S5_UPGRADE_FIXTURE_V1\n"
OPERATOR_HERMES = Path("/root/.hermes")
OPERATOR_SITE = Path("/root/.quant-v080-venv/lib/python3.12/site-packages")
PRODUCTION_APPROVAL = Path("/etc/quant-s6-radar/owner-hermes-upgrade.json")
SCHEMA = "QUANT_S5_MANAGED_UPGRADE_V2"
PACKAGES = ("quant_agent_bridge", "quant_core", "quant_transport")
RELEASE_PACKAGES = (*PACKAGES, "quant_research")
RELEASE_VERSIONS = {"1.0.0rc2", "1.0.0rc3"}
INSTALLER_FILES = {"INSTALLER", "RECORD", "REQUESTED", "direct_url.json"}
DIGEST = re.compile(r"[a-f0-9]{64}")


def _sha(data):
    return sha256(data).hexdigest()


@contextmanager
def _directory(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("MANAGED_PATH_NOT_CANONICAL")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    current = Path("/")
    try:
        for component in path.parts[1:]:
            current /= component
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            sticky_scratch = current in SCRATCH and info.st_uid == 0 and bool(mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.geteuid()) or (mode & 0o022 and not sticky_scratch):
                raise ValueError("MANAGED_ANCESTOR_PERMISSIONS")
        yield fd
    finally:
        os.close(fd)


def _read(root, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("MANAGED_PATH_NOT_CANONICAL")
    target = root / relative
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with _directory(target.parent) as parent:
        try:
            fd = os.open(target.name, flags, dir_fd=parent)
        except OSError as exc:
            if target.is_symlink():
                raise ValueError("MANAGED_SYMLINK") from exc
            raise
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            mode = stat.S_IMODE(info.st_mode)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT
                    or info.st_uid != os.geteuid() or mode & 0o022):
                raise ValueError("MANAGED_FILE_IDENTITY")
            raw = stream.read(LIMIT + 1)
            if len(raw) != info.st_size or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
                raise ValueError("MANAGED_FILE_CHANGED")
    return raw, mode


def _fsync_dir(path):
    with _directory(path) as fd:
        os.fsync(fd)


def _write(target, data, mode=0o600):
    with _directory(target.parent) as parent:
        name = ".s5-write-" + token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, target.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def _check_target(root, *, production):
    if production:
        if root != OPERATOR_HERMES or os.geteuid() != 0:
            raise ValueError("EXACT_OPERATOR_HERMES_TARGET_REQUIRED")
    elif root == OPERATOR_HERMES or not any(root != scratch and root.is_relative_to(scratch) for scratch in SCRATCH):
        raise ValueError("PRIVATE_SYNTHETIC_ROOT_REQUIRED")
    with _directory(root) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("MANAGED_PRIVATE_ROOT_REQUIRED")
    if production:
        if os.path.lexists(root / MARKER):
            raise ValueError("FIXTURE_TARGET_CANNOT_AUTHORIZE_PRODUCTION")
    elif _read(root, MARKER) != (MARKER_BYTES, 0o600):
        raise ValueError("REQUIRED_SYNTHETIC_FIXTURE_MARKER")


@contextmanager
def _lock(root):
    with _directory(root) as parent:
        fd = os.open(".s5-upgrade.lock", os.O_NOFOLLOW | os.O_CLOEXEC | os.O_CREAT | os.O_RDWR,
                     0o600, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("MANAGED_LOCK_INVALID")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield root / ".s5-upgrade"
        finally:
            os.close(fd)


def _replace_block(data, old, new):
    if not old or not new or data.count(old) != 1 or old != new and new in data:
        raise ValueError("AMBIGUOUS_MANAGED_BLOCK")
    start = data.index(old)
    end = start + len(old)
    if (start and data[start - 1:start] != b"\n") or (
        end < len(data) and not old.endswith(b"\n") and data[end:end + 1] != b"\n"
    ):
        raise ValueError("AMBIGUOUS_MANAGED_BLOCK")
    return data[:start] + new + data[end:]


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("DUPLICATE_UPGRADE_FIELDS")
    return dict(pairs)


def _manifest(path, pin):
    raw, _ = _read(path.parent, path.name)
    if _sha(raw) != pin:
        raise ValueError("RELEASE_MANIFEST_PIN_MISMATCH")
    return json.loads(raw, object_pairs_hook=_unique)


def _encode(manifest):
    return json.dumps(manifest, sort_keys=True).encode()


def _prepare(root, *, old_assets, new_assets, old_manifest, new_manifest, old_pin, new_pin):
    old_pins = _manifest(old_manifest, old_pin)["managed_assets"]
    new_pins = _manifest(new_manifest, new_pin)["managed_assets"]
    entries, payloads = {}, {}
    for index, (name, block) in enumerate(MANAGED.items()):
        old, _ = _read(old_assets, name)
        new, _ = _read(new_assets, name)
        if not (_sha(old) == old_pins[ASSET_PREFIX + name] and _sha(new) == new_pins[ASSET_PREFIX + name]):
            raise ValueError("MANAGED_ASSET_HASH_MISMATCH")
        current, mode = _read(root, name)
        if block:
            changed = _replace_block(current, old, new)
        elif current == old:
            changed = new
        else:
            raise ValueError("INSTALLED_MANAGED_ASSET_MISMATCH")
        entries[name] = {"index": index, "mode": mode, "old_sha": _sha(current), "new_sha": _sha(changed),
                         "backup_sha": _sha(old), "asset_sha": _sha(new)}
        payloads[index] = (old, new)
    return {"schema": SCHEMA, "old_release": old_pin, "new_release": new_pin, "managed": entries}, payloads


def _store(root, txn, manifest, payloads):
    if os.path.lexists(txn):
        raise ValueError("UPGRADE_PLAN_EXISTS")
    with tempfile.TemporaryDirectory(prefix=".s5-plan-", dir=root) as temporary:
        staged = Path(temporary) / "transaction"
        staged.mkdir(mode=0o700)
        for index, (old, new) in payloads.items():
            _write(staged / f"{index}.old", old)
            _write(staged / f"{index}.new", new)
        _write(staged / "manifest.json", _encode(manifest))
        os.rename(staged, txn)
        _fsync_dir(root)


def plan(root, **options):
    _check_target(root, production=False)
    with _lock(root) as txn:
        manifest, payloads = _prepare(root, **options)
        _store(root, txn, manifest, payloads)
    return manifest


def _read_plan(txn, pin):
    raw, mode = _read(txn, "manifest.json")
    manifest = json.loads(raw, object_pairs_hook=_unique)
    if (mode != 0o600 or _sha(raw) != pin or manifest["schema"] != SCHEMA
            or set(manifest["managed"]) != set(MANAGED)):
        raise ValueError("UPGRADE_PLAN_IDENTITY")
    return manifest


def execute(root, operation, *, manifest_pin):
    if operation not in {"apply", "rollback"}:
        raise ValueError("EXPLICIT_OPERATION_REQUIRED")
    _check_target(root, production=False)
    with _lock(root) as txn:
        manifest = _read_plan(txn, manifest_pin)
        return _apply(root, txn, manifest, operation)


def _apply(root, txn, manifest, operation, *, fence=None):
    direction = ("old", "new") if operation == "apply" else ("new", "old")
    writes = []
    for index, (name, block) in enumerate(MANAGED.items()):
        entry = manifest["managed"][name]
        old, _ = _read(txn, f"{index}.old")
        new, _ = _read(txn, f"{index}.new")
        current, mode = _read(root, name)
        if (index != entry["index"] or _sha(old) != entry["backup_sha"] or _sha(new) != entry["asset_sha"]
                or mode != entry["mode"]):
            raise ValueError("UPGRADE_BACKUP_OR_MODE_MISMATCH")
        source, target = (old, new) if operation == "apply" else (new, old)
        if _sha(current) == entry[direction[1] + "_sha"]:
            continue
        if _sha(current) != entry[direction[0] + "_sha"]:
            raise ValueError("MANAGED_FILE_CHANGED_SINCE_PLAN")
        update = _replace_block(current, source, target) if block else target
        if _sha(update) != entry[direction[1] + "_sha"]:
            raise ValueError("UPGRADE_TARGET_MISMATCH")
        writes.append((name, current, mode, update))
    for name, current, mode, update in writes:
        if fence is not None:
            fence()
        if _read(root, name) != (current, mode):
            raise ValueError("MANAGED_FILE_CHANGED_DURING_UPGRADE")
        _write(root / name, update, mode)
    return {"status": "APPLIED" if operation == "apply" else "ROLLED_BACK", "changed": len(writes)}



def _production_approval(path, root, operation, now):
    if path != PRODUCTION_APPROVAL:
        raise ValueError("PROTECTED_UPGRADE_APPROVAL_REQUIRED")
    raw, mode = _read(path.parent, path.name)
    if mode != 0o600 or len(raw) > 16_384:
        raise ValueError("UPGRADE_APPROVAL_PERMISSIONS")
    approval = json.loads(raw, object_pairs_hook=_unique)
    fields = {"schema", "approval_id", "action", "target", "release_manifest_sha256",
              "expected_previous_managed_sha256", "transaction_sha256", "valid_from_utc",
              "valid_until_utc", "revoked"}
    if (type(approval) is not dict or set(approval) != fields
            or approval["schema"] != "QUANT_S5_HERMES_UPGRADE_ONE_SHOT_V1"
            or approval["action"] != operation or approval["target"] != str(root)
            or approval["revoked"] is not False):
        raise ValueError("UPGRADE_APPROVAL_BINDING")
    for key in ("approval_id", "release_manifest_sha256", "expected_previous_managed_sha256", "transaction_sha256"):
        if not isinstance(approval[key], str) or not DIGEST.fullmatch(approval[key]):
            raise ValueError("UPGRADE_APPROVAL_PIN")
    try:
        start, end = (datetime.strptime(approval[key], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                      for key in ("valid_from_utc", "valid_until_utc"))
    except (TypeError, ValueError) as exc:
        raise ValueError("UPGRADE_APPROVAL_TIME") from exc
    if not start <= now < end or not timedelta(0) < end - start <= timedelta(minutes=15):
        raise ValueError("UPGRADE_APPROVAL_TIME")
    return approval, _sha(raw)


def _quiet_gateway(runner, mono_us):
    fields = ("Id,LoadState,ActiveState,SubState,MainPID,ControlPID,Job,"
              "NeedDaemonReload,InactiveEnterTimestampMonotonic")
    reply = runner(["systemctl", "show", "hermes-gateway.service", "--property=" + fields])
    if reply.returncode != 0 or len(reply.stdout) > 4096:
        raise ValueError("HERMES_QUIET_WINDOW_UNVERIFIED")
    pairs = [line.split("=", 1) for line in reply.stdout.splitlines()]
    if any(len(pair) != 2 for pair in pairs) or len({pair[0] for pair in pairs}) != len(pairs):
        raise ValueError("HERMES_QUIET_WINDOW_UNVERIFIED")
    observed = dict(pairs)
    expected = {"Id": "hermes-gateway.service", "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "MainPID": "0", "ControlPID": "0", "NeedDaemonReload": "no"}
    if any(observed.get(key) != value for key, value in expected.items()) or observed.get("Job") not in ("", "0"):
        raise ValueError("HERMES_QUIET_WINDOW_UNVERIFIED")
    stamp = int(observed.get("InactiveEnterTimestampMonotonic", "0"))
    if stamp <= 0 or mono_us() - stamp < 2_000_000:
        raise ValueError("HERMES_QUIET_WINDOW_UNVERIFIED")
    return stamp


def _managed_identity(manifest, side):
    key = "backup_sha" if side == "old" else "asset_sha"
    return _sha(_encode({name: entry[key] for name, entry in manifest["managed"].items()}))


def _release_layout(release):
    version = release.get("release_version") if type(release) is dict else None
    if not isinstance(version, str) or version not in RELEASE_VERSIONS:
        raise ValueError("UPGRADE_RELEASE_VERSION")
    if version == "1.0.0rc3" and release.get("schema") != "QUANT_S5_UNIFIED_RELEASE_V1":
        raise ValueError("UPGRADE_RELEASE_SCHEMA")
    metadata = {p: f"{p}-{version}.dist-info" for p in RELEASE_PACKAGES}
    pins = release.get("python_payloads")
    if type(pins) is not dict or not all(
        f"{p}/__init__.py" in pins and f"{dist}/METADATA" in pins for p, dist in metadata.items()
    ):
        raise ValueError("UPGRADE_INSTALLED_PINS_REQUIRED")
    roots = set(metadata) | set(metadata.values())
    for name, expected in pins.items():
        parts = name.split("/")
        if (len(parts) < 2 or parts[0] not in roots or set(parts) & {"", ".", ".."}
                or any(not 32 <= ord(char) < 127 or char in "\\:" for char in name)):
            raise ValueError("UPGRADE_INSTALLED_PIN_PATH")
        if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
            raise ValueError("UPGRADE_INSTALLED_PIN_DIGEST")
    assets = release.get("managed_assets")
    if type(assets) is not dict or not all(
        isinstance(assets.get(ASSET_PREFIX + name), str) and DIGEST.fullmatch(assets[ASSET_PREFIX + name])
        for name in MANAGED
    ):
        raise ValueError("UPGRADE_MANAGED_ASSET_PINS_REQUIRED")
    return version, metadata, pins


def _verify_rc3_inventory(site, relative, pins, *, distribution=False):
    with _directory(site / relative) as fd:
        for name in os.listdir(fd):
            child = relative + "/" + name
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode) and not distribution and name != "__pycache__":
                _verify_rc3_inventory(site, child, pins)
            elif not stat.S_ISREG(mode) or (child not in pins and not (distribution and name in INSTALLER_FILES)):
                raise ValueError("UPGRADE_UNPINNED_INSTALLED_FILE")
            elif child not in pins:
                _read(site, child)


def _operator_compatibility(root, release):
    version, metadata, pins = _release_layout(release)
    site = OPERATOR_SITE
    links = root / "plugins/quant-s5/quant_lib"
    with _directory(links) as fd:
        for package in PACKAGES:
            link_info = os.stat(package, dir_fd=fd, follow_symlinks=False)
            if (link_info.st_uid != 0 or not stat.S_ISLNK(link_info.st_mode)
                    or (links / package).resolve(strict=True) != site / package):
                raise ValueError("UPGRADE_PACKAGE_LINK_IDENTITY")
    with _directory(site) as fd:
        candidates = set()
        for name in os.listdir(fd):
            identity = re.split(r"\.(?:dist|egg)[-_]info$", name, flags=re.IGNORECASE)
            if len(identity) == 2:
                normalized = re.sub(r"[-_.]+", "-", identity[0]).lower()
                if any(normalized == p or normalized.startswith(p + "-")
                       for p in (package.replace("_", "-") for package in metadata)):
                    candidates.add(name)
        if candidates != set(metadata.values()):
            raise ValueError("UPGRADE_DISTRIBUTION_CANDIDATES")
    for name, expected in pins.items():
        data, _ = _read(site, name)
        if _sha(data) != expected:
            raise ValueError("UPGRADE_INSTALLED_IDENTITY_DRIFT")
    for package, dist in metadata.items():
        data, _ = _read(site, dist + "/METADATA")
        message = BytesHeaderParser().parsebytes(data)
        if (_sha(data) != pins[dist + "/METADATA"] or message.defects
                or message.get_all("Name") != [package.replace("_", "-")]
                or message.get_all("Version") != [version]):
            raise ValueError("UPGRADE_INSTALLED_METADATA")
        if version == "1.0.0rc3":
            _verify_rc3_inventory(site, package, pins)
            _verify_rc3_inventory(site, dist, pins, distribution=True)


def _claim_production(root, approval):
    directory = root / ".s5-upgrade-approvals"
    with _directory(root) as parent:
        try:
            os.mkdir(directory.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    with _directory(directory) as parent:
        info = os.fstat(parent)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("UPGRADE_APPROVAL_LEDGER_PERMISSIONS")
        try:
            fd = os.open(approval["approval_id"], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
        except FileExistsError as exc:
            raise ValueError("UPGRADE_APPROVAL_CONSUMED") from exc
        with os.fdopen(fd, "wb") as stream:
            stream.write(_encode({key: approval[key] for key in ("action", "transaction_sha256")}))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parent)


def production(root, operation, *, options, manifest_pin=None, approval_path=None,
               runner=None, clock=None, mono_us=None):
    _check_target(root, production=True)
    if operation not in {"plan", "apply", "rollback"}:
        raise ValueError("EXPLICIT_OPERATION_REQUIRED")
    if operation == "plan":
        _release_layout(_manifest(options["old_manifest"], options["old_pin"]))
        manifest, _ = _prepare(root, **options)
        release = _manifest(options["new_manifest"], options["new_pin"])
        _operator_compatibility(root, release)
        return {"status": "READ_ONLY_PLAN", "transaction_sha256": _sha(_encode(manifest)),
                "previous_managed_sha256": _managed_identity(manifest, "old"),
                "new_managed_sha256": _managed_identity(manifest, "new")}
    runner = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False))
    clock = clock or (lambda: datetime.now(timezone.utc))
    mono_us = mono_us or (lambda: monotonic_ns() // 1000)
    approval, approved_bytes = _production_approval(approval_path, root, operation, clock())
    if manifest_pin != approval["transaction_sha256"]:
        raise ValueError("UPGRADE_TRANSACTION_PIN")
    quiet = _quiet_gateway(runner, mono_us)
    release_key = "new" if operation == "apply" else "old"
    release_pin = options[release_key + "_pin"]
    if release_pin != approval["release_manifest_sha256"]:
        raise ValueError("UPGRADE_APPROVAL_RELEASE")
    release = _manifest(options[release_key + "_manifest"], release_pin)
    other = "old" if release_key == "new" else "new"
    _release_layout(_manifest(options[other + "_manifest"], options[other + "_pin"]))

    def fence():
        if (_production_approval(approval_path, root, operation, clock())[1] != approved_bytes
                or _quiet_gateway(runner, mono_us) != quiet):
            raise ValueError("UPGRADE_AUTHORIZATION_OR_QUIET_WINDOW_CHANGED")

    with _lock(root) as txn:
        _check_target(root, production=True)
        _operator_compatibility(root, release)
        prepare = operation == "apply" and not os.path.lexists(txn)
        if prepare:
            manifest, payloads = _prepare(root, **options)
            if _sha(_encode(manifest)) != manifest_pin:
                raise ValueError("UPGRADE_TRANSACTION_PIN")
        else:
            manifest = _read_plan(txn, manifest_pin)
        previous = "old" if operation == "apply" else "new"
        if (any(manifest[side + "_release"] != options[side + "_pin"] for side in ("old", "new"))
                or _managed_identity(manifest, previous) != approval["expected_previous_managed_sha256"]):
            raise ValueError("UPGRADE_PREVIOUS_MANAGED_IDENTITY")
        fence()
        _claim_production(root, approval)
        if prepare:
            _store(root, txn, manifest, payloads)
        result = _apply(root, txn, manifest, operation, fence=fence)
        fence()
        _operator_compatibility(root, release)
    return result | {"transaction_sha256": manifest_pin, "release_manifest_sha256": release_pin}


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("operation", nargs="?", choices=("plan", "apply", "rollback"), default="plan")
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--synthetic-root", type=Path)
    targets.add_argument("--target-hermes", type=Path)
    parser.add_argument("--approval", type=Path)
    for flag in ("old-assets", "new-assets", "old-manifest", "new-manifest"):
        parser.add_argument("--" + flag, type=Path)
    for flag in ("old-pin", "new-pin", "manifest-pin"):
        parser.add_argument("--" + flag)
    args = parser.parse_args(argv)
    if args.operation != "plan" and args.manifest_pin is None:
        parser.error("apply and rollback require a transaction SHA256")
    required = ("old_assets", "new_assets", "old_manifest", "new_manifest", "old_pin", "new_pin")
    options = {name: getattr(args, name) for name in required}
    if args.operation == "plan" or args.target_hermes is not None:
        if any(value is None for value in options.values()):
            parser.error("both release manifests, asset directories and pins are required")
    if args.target_hermes is not None:
        if args.operation != "plan" and args.approval is None:
            parser.error("production apply and rollback require the protected Owner approval")
        result = production(args.target_hermes, args.operation, options=options,
                            manifest_pin=args.manifest_pin, approval_path=args.approval)
    elif args.approval is not None:
        parser.error("synthetic operations cannot use a production approval")
    elif args.operation == "plan":
        result = plan(args.synthetic_root, **options)
    else:
        result = execute(args.synthetic_root, args.operation, manifest_pin=args.manifest_pin)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        # Never print JSON values, file content or subprocess output from Operator paths.
        message = str(error) if isinstance(error, ValueError) and re.fullmatch(r"[A-Z_]+", str(error)) else type(error).__name__
        raise SystemExit("UPGRADE_REFUSED " + message) from None
