import importlib.util
import json
from datetime import UTC
from hashlib import sha256
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets/local_upgrade.py"
spec = importlib.util.spec_from_file_location("local_upgrade", SCRIPT)
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


def fixture(tmp_path):
    root, old, new = [tmp_path / name for name in ("synthetic-hermes", "old", "new")]
    for path in (root, old, new):
        path.mkdir(mode=0o700)
    (root / upgrade.MARKER).write_bytes(upgrade.MARKER_BYTES)
    (root / upgrade.MARKER).chmod(0o600)
    pins = ({}, {})
    original = {}
    for index, (name, block) in enumerate(upgrade.MANAGED.items()):
        before, after = f"old managed {index}\n".encode(), f"new managed {index}\n".encode()
        original[name] = b"user notes\n" + before + b"user suffix\n" if block else before
        for directory, data in ((root, original[name]), (old, before), (new, after)):
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o600)
        for group, data in zip(pins, (before, after), strict=True):
            group[upgrade.ASSET_PREFIX + name] = sha256(data).hexdigest()
    for name in ("config.yaml", "memories/USER.md", "sender-map.json"):
        (root / name).write_text("synthetic user bytes")
    (root / "plugins/unrelated").symlink_to("../config.yaml")
    options = {"old_assets": old, "new_assets": new}
    for name, group in zip(("old", "new"), pins, strict=True):
        manifest = tmp_path / (name + ".json")
        raw = json.dumps({"managed_assets": group}).encode()
        manifest.write_bytes(raw)
        options[name + "_manifest"] = manifest
        options[name + "_pin"] = sha256(raw).hexdigest()
    return root, options, original


def test_interruption_apply_resume_and_verified_rollback(tmp_path, monkeypatch):
    root, options, original = fixture(tmp_path)
    upgrade.plan(root, **options)
    pin = sha256((root / ".s5-upgrade/manifest.json").read_bytes()).hexdigest()
    write = upgrade._write
    calls = []

    def interrupt(path, data, mode):
        if calls:
            raise OSError("interrupted")
        calls.append(path)
        write(path, data, mode)

    monkeypatch.setattr(upgrade, "_write", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        upgrade.execute(root, "apply", manifest_pin=pin)
    monkeypatch.setattr(upgrade, "_write", write)
    assert upgrade.execute(root, "apply", manifest_pin=pin)["changed"] == len(original) - 1
    assert upgrade.execute(root, "apply", manifest_pin=pin)["changed"] == 0
    assert b"user notes" in (root / "SOUL.md").read_bytes()
    assert upgrade.execute(root, "rollback", manifest_pin=pin)["changed"] == len(original)
    assert {name: (root / name).read_bytes() for name in original} == original
    assert (root / "plugins/unrelated").is_symlink()
    assert all((root / name).read_text() == "synthetic user bytes"
               for name in ("config.yaml", "memories/USER.md", "sender-map.json"))


@pytest.mark.parametrize("case", ["ambiguous", "symlink", "tampered_backup"])
def test_upgrade_refuses_unsafe_identity(tmp_path, case):
    root, options, _ = fixture(tmp_path)
    soul = root / "SOUL.md"
    if case == "ambiguous":
        soul.write_bytes(soul.read_bytes() * 2)
    elif case == "symlink":
        soul.rename(root / "outside")
        soul.symlink_to("outside")
    else:
        upgrade.plan(root, **options)
        pin = sha256((root / ".s5-upgrade/manifest.json").read_bytes()).hexdigest()
        (root / ".s5-upgrade/0.old").write_bytes(b"tampered")
        with pytest.raises(ValueError, match="BACKUP"):
            upgrade.execute(root, "apply", manifest_pin=pin)
        return
    with pytest.raises(ValueError, match="AMBIGUOUS|SYMLINK"):
        upgrade.plan(root, **options)


def test_synthetic_target_requires_marker_and_no_symlink_ancestor(tmp_path):
    root, options, _ = fixture(tmp_path)
    marker = root / upgrade.MARKER
    marker.chmod(0o644)
    with pytest.raises(ValueError, match="FIXTURE_MARKER"):
        upgrade.plan(root, **options)
    marker.chmod(0o600)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        upgrade.plan(alias, **options)
    with pytest.raises(ValueError, match="EXACT_OPERATOR_HERMES_TARGET"):
        upgrade.production(root, "plan", options=options)
    with pytest.raises(ValueError, match="NOT_CANONICAL"):
        upgrade.plan(root / ".." / root.name, **options)


@pytest.fixture
def production_shape(tmp_path, monkeypatch):
    from datetime import datetime
    from subprocess import CompletedProcess

    root, options, original = fixture(tmp_path)
    site = tmp_path / "operator-site"
    site.mkdir(mode=0o700)
    links = root / "plugins/quant-s5/quant_lib"
    links.mkdir(mode=0o700)
    monkeypatch.setattr(upgrade, "OPERATOR_HERMES", root)
    monkeypatch.setattr(upgrade, "OPERATOR_SITE", site)
    approval = tmp_path / "owner-only" / "approval.json"
    approval.parent.mkdir(mode=0o700)
    monkeypatch.setattr(upgrade, "PRODUCTION_APPROVAL", approval)
    for package in (*upgrade.PACKAGES, "quant_research"):
        (site / package).mkdir(mode=0o700)
        if package in upgrade.PACKAGES:
            (links / package).symlink_to(site / package, target_is_directory=True)

    def payload(side, version="1.0.0rc2", installed_site=site):
        pins = {}
        for package in (*upgrade.PACKAGES, "quant_research"):
            for name, data in (
                (package + "/__init__.py", f"# mock {side}\n".encode()),
                (f"{package}-{version}.dist-info/METADATA",
                 f"Name: {package.replace('_', '-')}\nVersion: {version}\n".encode()),
            ):
                path = installed_site / name
                path.parent.mkdir(mode=0o700, exist_ok=True)
                path.write_bytes(data)
                pins[name] = sha256(data).hexdigest()
        return pins

    for side in ("old", "new"):
        manifest_path = options[side + "_manifest"]
        manifest = json.loads(manifest_path.read_text())
        manifest.update(release_version="1.0.0rc2", python_payloads=payload(side))
        raw = json.dumps(manifest).encode()
        manifest_path.write_bytes(raw)
        options[side + "_pin"] = sha256(raw).hexdigest()

    def systemd(argv, *, state="inactive"):
        assert argv[:3] == ["systemctl", "show", "hermes-gateway.service"]
        return CompletedProcess(argv, 0, (
            "Id=hermes-gateway.service\nLoadState=loaded\nActiveState=" + state
            + "\nSubState=dead\nMainPID=0\nControlPID=0\nJob=\nNeedDaemonReload=no\n"
            "InactiveEnterTimestampMonotonic=1000000\n"
        ), "")

    tool = {"options": options, "runner": systemd,
            "clock": lambda: datetime(2025, 1, 1, 0, 1, tzinfo=UTC), "mono_us": lambda: 4_000_000}
    return root, site, links, approval, original, payload, tool


def test_production_plan_apply_replay_and_rollback_on_simulated_host(production_shape):
    root, _, _, approval, original, payload, tool = production_shape
    with pytest.raises(ValueError, match="FIXTURE_TARGET"):
        upgrade.production(root, "plan", **tool)
    (root / upgrade.MARKER).unlink()
    preview = upgrade.production(root, "plan", **tool)
    assert preview["status"] == "READ_ONLY_PLAN"
    assert not (root / ".s5-upgrade.lock").exists()
    with pytest.raises(ValueError, match="PROTECTED_UPGRADE_APPROVAL_REQUIRED"):
        upgrade.production(root, "apply", **tool)
    assert not (root / ".s5-upgrade.lock").exists()

    def authorize(operation, identity, char, **changes):
        side = "old" if operation == "rollback" else "new"
        approval.write_text(json.dumps({
            "schema": "QUANT_S5_HERMES_UPGRADE_ONE_SHOT_V1", "approval_id": char * 64,
            "action": operation, "target": str(root), "release_manifest_sha256": tool["options"][side + "_pin"],
            "expected_previous_managed_sha256": preview[identity], "transaction_sha256": preview["transaction_sha256"],
            "valid_from_utc": "2025-01-01T00:00:00Z", "valid_until_utc": "2025-01-01T00:05:00Z", "revoked": False,
        } | changes))
        approval.chmod(0o600)

    apply = {"manifest_pin": preview["transaction_sha256"], "approval_path": approval, **tool}
    authorize("apply", "previous_managed_sha256", "1", valid_until_utc="2025-01-01T00:00:30Z")
    with pytest.raises(ValueError, match="APPROVAL_TIME"):
        upgrade.production(root, "apply", **apply)
    authorize("apply", "previous_managed_sha256", "1", release_manifest_sha256="3" * 64)
    with pytest.raises(ValueError, match="APPROVAL_RELEASE"):
        upgrade.production(root, "apply", **apply)
    authorize("apply", "previous_managed_sha256", "1")
    with pytest.raises(ValueError, match="QUIET_WINDOW"):
        upgrade.production(root, "apply", **(apply | {"runner": lambda cmd: tool["runner"](cmd, state="active")}))
    assert not (root / ".s5-upgrade").exists()
    outcome = upgrade.production(root, "apply", **apply)
    assert outcome["changed"] == len(original)
    with pytest.raises(ValueError, match="APPROVAL_CONSUMED"):
        upgrade.production(root, "apply", **apply)

    # Separate rollback approval and independently staged old package identity.
    payload("old")
    authorize("rollback", "new_managed_sha256", "2")
    result = upgrade.production(root, "rollback", **apply)
    assert result["status"] == "ROLLED_BACK"
    assert {name: (root / name).read_bytes() for name in original} == original
    assert (root / "plugins/unrelated").is_symlink()
    assert (root / "memories/USER.md").read_text() == "synthetic user bytes"


def test_production_rejects_package_link_drift(production_shape):
    root, site, links, _, _, _, tool = production_shape
    (root / upgrade.MARKER).unlink()
    (links / "quant_core").unlink()
    (links / "quant_core").symlink_to(site / "quant_transport", target_is_directory=True)
    with pytest.raises(ValueError, match="LINK_IDENTITY"):
        upgrade.production(root, "plan", **tool)


def test_production_rc3_plan_requires_exchanged_site(production_shape):
    root, site, _, _, _, payload, tool = production_shape
    (root / upgrade.MARKER).unlink()
    candidate = site.with_name("candidate-site")
    candidate.mkdir(mode=0o700)
    options = tool["options"]
    path = options["new_manifest"]
    manifest = json.loads(path.read_bytes())
    manifest.update(schema="QUANT_S5_UNIFIED_RELEASE_V1", release_version="1.0.0rc3",
                    python_payloads=payload("new", "1.0.0rc3", candidate))
    path.write_text(json.dumps(manifest))
    options["new_pin"] = sha256(path.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="DISTRIBUTION_CANDIDATES"):
        upgrade.production(root, "plan", **tool)

    old = site.with_name("old-site")
    site.rename(old)
    candidate.rename(site)
    assert upgrade.production(root, "plan", **tool)["status"] == "READ_ONLY_PLAN"
    assert not (root / ".s5-upgrade.lock").exists()


@pytest.mark.parametrize(("case", "error"), [
    ("version", "RELEASE_VERSION"),
    ("schema", "RELEASE_SCHEMA"),
    ("missing", "PINS_REQUIRED"),
    ("alias", "DISTRIBUTION_CANDIDATES"),
    ("egg_info", "DISTRIBUTION_CANDIDATES"),
    ("mixed", "DISTRIBUTION_CANDIDATES"),
    ("symlink", "SYMLINK"),
    ("wrong_version", "INSTALLED_METADATA"),
    ("duplicate_version", "INSTALLED_METADATA"),
    ("wrong_name", "INSTALLED_METADATA"),
    ("missing_name", "INSTALLED_METADATA"),
    ("duplicate_name", "INSTALLED_METADATA"),
    ("traversal", "PIN_PATH"),
    ("noncanonical", "PIN_PATH"),
    ("unknown_root", "PIN_PATH"),
    ("bad_hash", "PIN_DIGEST"),
    ("byte_drift", "IDENTITY_DRIFT"),
    ("extra_executable", "UNPINNED_INSTALLED_FILE"),
])
def test_production_rc3_installed_identity_refusals(production_shape, case, error):
    root, site, _, _, _, payload, _ = production_shape
    for path in site.glob("*.dist-info"):
        (path / "METADATA").unlink()
        path.rmdir()
    version = "1.0.0rc3"
    pins = payload("new", version)
    meta = f"quant_research-{version}.dist-info/METADATA"
    metadata = (site / meta).read_bytes()
    releases = {
        "schema": "QUANT_S5_UNIFIED_RELEASE_V1",
        "release_version": version,
        "python_payloads": pins,
        "managed_assets": {upgrade.ASSET_PREFIX + name: "e" * 64 for name in upgrade.MANAGED},
    }
    if case == "version":
        releases["release_version"] = "1.0.0rc4"
    elif case == "schema":
        releases["schema"] = "UNRECOGNIZED"
    elif case == "missing":
        del pins[meta]
    elif case in {"alias", "mixed", "egg_info"}:
        name = {"alias": "Quant.Core-1.0.0rc3.dist-info", "mixed": "quant_core-1.0.0rc2.dist-info",
                "egg_info": "quant_research.egg-info"}[case]
        (site / name).mkdir()
    elif case == "symlink":
        (site / meta).unlink()
        (site / meta).symlink_to(site / "quant_research/__init__.py")
    elif case in {"wrong_version", "duplicate_version", "wrong_name", "missing_name", "duplicate_name"}:
        raw = {
            "wrong_version": metadata.replace(b"rc3", b"rc2"),
            "duplicate_version": metadata + b"version: 1.0.0rc3\n",
            "wrong_name": metadata.replace(b"quant-research", b"quant-core"),
            "missing_name": metadata.split(b"\n", 1)[1],
            "duplicate_name": metadata + b"name: quant-research\n",
        }[case]
        (site / meta).write_bytes(raw)
        pins[meta] = sha256(raw).hexdigest()
    elif case == "traversal":
        pins["quant_core/../quant_core/__init__.py"] = pins["quant_core/__init__.py"]
    elif case == "noncanonical":
        pins["quant_core//__init__.py"] = pins["quant_core/__init__.py"]
    elif case == "unknown_root":
        pins["unrelated/__init__.py"] = pins["quant_core/__init__.py"]
    elif case == "bad_hash":
        pins[meta] = "Z" * 64
    elif case == "byte_drift":
        (site / meta).write_bytes(metadata + b"\n")
    elif case == "extra_executable":
        (site / "quant_core/unpinned.pyc").write_bytes(b"synthetic")

    with pytest.raises(ValueError, match=error):
        upgrade._operator_compatibility(root, releases)
