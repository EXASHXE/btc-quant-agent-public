from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar/check_hermes_rc2.py"
spec = importlib.util.spec_from_file_location("s5_runtime_checker", SCRIPT)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


JOURNAL_CASES = ("ok", "wrong_pid", "wrong_unit", "wrong_ticks", "wrong_origin",
                 "wrong_bytes", "replay", "duplicate", "stale_record", "old_process")


@pytest.mark.parametrize(("version", "case"), [
    *((version, case) for version in ("1.0.0rc2", "1.0.0rc3") for case in JOURNAL_CASES),
    *(("1.0.0rc3", case) for case in (
        "wrong_manifest_version", "no_manifest_version", "wrong_expected_version", "wrong_installed_version",
        "wrong_research_name", "wrong_research_version", "duplicate_research_name", "missing_metadata_pin",
        "mixed_install", "noncanonical_origin", "bad_nonce", "duplicate_challenge", "disk_only",
    )),
])
def test_native_journal_evidence_adapter(tmp_path, monkeypatch, version, case):
    venv = tmp_path / "venv"
    site = venv / "lib/python3.12/site-packages"
    plugin, proc, private = [tmp_path / name for name in ("plugin", "proc", "private")]
    for path in (site, plugin, proc, private):
        path.mkdir(mode=0o700, parents=True)
    module_names = (*checker.PACKAGES, "quant_agent_bridge.facade", "quant_agent_bridge.stage8_facade",
                    "quant_core.model", "quant_transport.routes")
    modules, pins = {}, {}
    for name in module_names:
        relative = name.replace(".", "/") + ("/__init__.py" if "." not in name else ".py")
        path = site / relative
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"# synthetic source\n")
        pins[relative] = sha256(path.read_bytes()).hexdigest()
        modules[name] = {"origin": str(path), "sha256": pins[relative]}
    if version == "1.0.0rc2":
        for relative in ("quant_research/__init__.py", "quant_research-1.0.0rc2.dist-info/METADATA"):
            path = site / relative
            path.parent.mkdir()
            path.write_bytes(b"Version: 1.0.0rc2\n")
            pins[relative] = sha256(path.read_bytes()).hexdigest()
    else:
        research = site / "quant_research/__init__.py"
        research.parent.mkdir()
        research.write_bytes(b"# installed only\n")
        pins["quant_research/__init__.py"] = sha256(research.read_bytes()).hexdigest()
        links = plugin / "quant_lib"
        links.mkdir()
        for package in (*checker.PACKAGES, "quant_research"):
            if package in checker.PACKAGES:
                (links / package).symlink_to(site / package)
            relative = f"{package}-{version}.dist-info/METADATA"
            path = site / relative
            path.parent.mkdir()
            metadata = f"Name: {package.replace('_', '-')}\nVersion: {version}\n"
            if package == "quant_research":
                if case == "wrong_research_name":
                    metadata = metadata.replace("quant-research", "quant-core")
                elif case == "wrong_research_version":
                    metadata = metadata.replace("rc3", "rc2")
                elif case == "duplicate_research_name":
                    metadata += "name: quant-research\n"
            if package == "quant_core" and case == "wrong_installed_version":
                metadata = metadata.replace("rc3", "rc2")
            path.write_text(metadata)
            os.utime(path, (1_900_000_000, 1_900_000_000))
            if package != "quant_research" or case != "missing_metadata_pin":
                pins[relative] = sha256(path.read_bytes()).hexdigest()
        if case == "mixed_install":
            (site / "quant_core-1.0.0rc2.dist-info").mkdir()
    (plugin / "__init__.py").write_bytes(b"# staged plugin")
    manifest = tmp_path / "manifest.json"
    release = {"python_payloads": pins, "managed_assets": {
        checker.PLUGIN_ASSET: sha256((plugin / "__init__.py").read_bytes()).hexdigest()}}
    if version == "1.0.0rc3":
        release["schema"] = "QUANT_S5_UNIFIED_RELEASE_V1"
        if case != "no_manifest_version":
            release["release_version"] = "1.0.0rc2" if case == "wrong_manifest_version" else version
    manifest.write_text(json.dumps(release))
    start = 2_000_000_010
    issued = start * 1000 - 5_000
    stamp = start * 1000 + 1
    request = {"nonce": "1" * 64, "manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
               "issued_ms": issued, "expires_ms": stamp + 1000}
    challenge = private / "challenge.json"
    if case == "bad_nonce":
        request["nonce"] = "invalid"
    raw_challenge = json.dumps(request)
    if case == "duplicate_challenge":
        raw_challenge = raw_challenge[:-1] + ', "nonce": "' + request["nonce"] + '"}'
    challenge.write_text(raw_challenge)
    challenge.chmod(0o600)
    pid, ticks = 4242, 12_000
    (proc / "stat").write_text(f"btime {start - ticks // os.sysconf('SC_CLK_TCK')}\n")
    (proc / str(pid)).mkdir()
    (proc / str(pid) / "stat").write_text("4242 (python) " + " ".join(["S", *(["0"] * 18), str(ticks)]))
    (proc / str(pid) / "cgroup").write_text("0::/system.slice/hermes-gateway.service\n")
    boot_file = proc / "sys/kernel/random/boot_id"
    boot_file.parent.mkdir(parents=True)
    boot_file.write_text("abcdefgh\n")
    evidence = {"schema": "quant-s5-runtime-probe-v2", "pid": pid, "start_ticks": ticks, "modules": modules,
                "nonce": request["nonce"], "manifest_sha256": request["manifest_sha256"]}
    record = {"_TRANSPORT": "journal", "_SYSTEMD_UNIT": "hermes-gateway.service", "_PID": str(pid),
              "_BOOT_ID": "abcdefgh", "__REALTIME_TIMESTAMP": str(stamp * 1000)}
    if case == "wrong_pid":
        record["_PID"] = "4243"
    elif case == "wrong_unit":
        record["_SYSTEMD_UNIT"] = "other.service"
    elif case == "wrong_ticks":
        evidence["start_ticks"] += 1
    elif case == "wrong_origin":
        modules["quant_core"]["origin"] = str(tmp_path / "__init__.py")
    elif case == "noncanonical_origin":
        modules["quant_core"]["origin"] = str(site) + "/quant_core//__init__.py"
    elif case == "wrong_bytes":
        (site / "quant_core/__init__.py").write_bytes(b"mutated")
    elif case == "replay":
        evidence["nonce"] = "2" * 64
    elif case == "stale_record":
        record["__REALTIME_TIMESTAMP"] = str((issued - 1) * 1000)
    elif case == "old_process":
        start -= 20
    record["MESSAGE"] = checker.PROBE_PREFIX + json.dumps(evidence)

    def runner(args):
        assert args[0] == "journalctl" and "_PID=4242" in args and "_TRANSPORT=journal" in args
        line = json.dumps(record) + "\n"
        return subprocess.CompletedProcess(args, 0, line * (2 if case == "duplicate" else 1), "")

    expected = "1.0.0rc2" if case == "wrong_expected_version" else version
    valid, observed = checker._evaluate_runtime_probe(
        journal_runner=runner, service="hermes-gateway.service", pid=pid, proc_root=proc, started=start,
        site=site, plugin_dir=plugin, challenge_path=challenge, manifest_path=manifest,
        now_ms=stamp + 1, expected_version=expected,
    )
    assert valid == (case in {"ok", "disk_only"})
    if valid:
        assert observed["research"]["state"] == "INSTALLED_IDENTITY_VERIFIED"
    if version == "1.0.0rc3":
        if case == "old_process":
            (proc / "stat").write_text(f"btime {start - ticks // os.sysconf('SC_CLK_TCK')}\n")

        def systemd(args):
            assert args[:3] == ["systemctl", "show", "hermes-gateway.service"]
            return subprocess.CompletedProcess(args, 0, "MainPID=4242\nActiveState=active\nSubState=running\n", "")

        inspect = checker.inspect_hermes_rc2
        monkeypatch.setattr(checker, "PROBE_CHALLENGE", challenge)
        monkeypatch.setattr(checker, "inspect_hermes_rc2", lambda **kw: inspect(
            **kw, runner=systemd, journal_runner=runner, proc_root=proc,
            release_manifest=manifest, now_ms=stamp + 1,
        ))
        reports = []
        monkeypatch.setattr(checker, "print", lambda raw: reports.append(json.loads(raw)), raising=False)
        args = ["--venv", str(venv), "--plugin-dir", str(plugin), "--expected-version", expected]
        if case != "disk_only":
            args.append("--verify-startup-proof")
        assert checker.main(args) == (0 if case == "ok" else 2)
        report, = reports
        assert report["rc2_runtime_confirmed"] is False
        assert report["runtime_confirmed"] is (case == "ok")
        assert (report["status"] == "RC3_RUNTIME_CONFIRMED") is (case == "ok")


def test_import_witness_executes_pinned_bytes_even_when_disk_changes(tmp_path, monkeypatch):
    plugin_path = SCRIPT.parents[2] / checker.PLUGIN_ASSET
    source = plugin_path.read_text()
    # Load only the startup helpers. Gateway APIs see no change and aren't needed for this test.
    preamble = source[:source.index("from gateway.session_context")]
    module = {"__file__": str(plugin_path)}
    exec(compile(preamble, str(plugin_path), "exec"), module)
    root = tmp_path / "site"
    root.mkdir()
    package = root / "quant_core"
    package.mkdir()
    path = package / "__init__.py"
    approved = b"MARKER = 'verified'\n"
    path.write_bytes(approved)
    monkeypatch.syspath_prepend(str(root))
    finder = module["_VerifiedSourceFinder"](root, {"quant_core/__init__.py": sha256(approved).hexdigest()})
    spec = finder.find_spec("quant_core")
    path.write_bytes(b"MARKER = 'different disk content'\n")
    isolated_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated_module)
    assert isolated_module.MARKER == "verified"
    assert finder.modules["quant_core"]["sha256"] == sha256(approved).hexdigest()
    assert finder.find_spec("quant_core") is None and finder.invalid


def test_armed_full_plugin_compilation_on_operator_and_hermes_python(tmp_path):
    import os
    import shutil
    import sys

    repo = SCRIPT.parents[2]
    scratch = tmp_path / "armed"
    scratch.mkdir(mode=0o700)
    site = scratch / "site"
    site.mkdir(mode=0o700)
    for name in checker.PACKAGES:
        shutil.copytree(repo / "packages" / name / "src" / name, site / name,
                        ignore=shutil.ignore_patterns("__pycache__"))
    plugin = scratch / "__init__.py"
    plugin.write_bytes((repo / checker.PLUGIN_ASSET).read_bytes())
    script = scratch / "probe-fixture.py"
    script.write_text(r'''
from hashlib import sha256
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import types

scratch = Path(sys.argv[1])
site = scratch / "site"
plugin = scratch / "__init__.py"
sys.path.insert(0, str(site))
gateway = types.ModuleType("gateway")
gateway.__path__ = []
session = types.ModuleType("gateway.session_context")
session._SESSION_TURN_EVENT = None
session.bound_session_env = None
sys.modules["gateway"] = gateway
sys.modules["gateway.session_context"] = session
os.environ.pop("QUANT_S5_RUNTIME_PROBE", None)
spec = importlib.util.spec_from_file_location("fixture_hermes_plugin", plugin)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
executed = module._PLUGIN_CODE
assert compile(plugin.read_bytes(), executed.co_filename, "exec",
               dont_inherit=True, optimize=sys.flags.optimize) == executed
for name in list(sys.modules):
    if name.split(".")[0] in module._PACKAGE_NAMES:
        del sys.modules[name]
directory = scratch / "challenge"
directory.mkdir(mode=0o700, exist_ok=True)
challenge = directory / "challenge.json"
manifest = scratch / "manifest.json"
cgroup = scratch / "cgroup"
cgroup.write_text("0::/system.slice/hermes-gateway.service\n")

def arm_inputs():
    pins = {p.relative_to(site).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in site.rglob("*.py")}
    manifest.write_text(json.dumps({"managed_assets": {module._PLUGIN_ASSET: sha256(plugin.read_bytes()).hexdigest()},
                                   "python_payloads": pins}))
    now = time.time_ns() // 1_000_000
    challenge.write_text(json.dumps({"nonce": "1" * 64, "issued_ms": now - 1000, "expires_ms": now + 30000,
                                      "manifest_sha256": sha256(manifest.read_bytes()).hexdigest()}))
    challenge.chmod(0o600)

arm_inputs()
os.environ["QUANT_S5_RUNTIME_PROBE"] = "1"
kwargs = {"directory": directory, "manifest": manifest, "site": site, "cgroup": cgroup}
armed = module._arm_probe(**kwargs)
assert armed, "actual full-plugin code equality must hold when armed"
_, finder = armed
try:
    for name in ("quant_core.model", "quant_transport.routes", "quant_agent_bridge.facade"):
        importlib.import_module(name)
    assert not finder.invalid and module._PACKAGE_NAMES <= finder.modules.keys()
    assert "quant_research" not in sys.modules
finally:
    sys.meta_path.remove(finder)

for name in list(sys.modules):
    if name.split(".")[0] in module._PACKAGE_NAMES:
        del sys.modules[name]
plugin.write_bytes(plugin.read_bytes() + b"\nUNEXECUTED_DRIFT = True\n")
arm_inputs()
assert module._arm_probe(**kwargs) is None
print(sys.version.split()[0], "ARMED_FULL_PLUGIN_EQUALITY_AND_PINNED_IMPORTS_PASSED")
''')
    versions = [sys.executable]
    if hermes := os.environ.get("QUANT_HERMES_PYTHON"):
        versions.append(hermes)
    original = plugin.read_bytes()
    for interpreter in versions:
        plugin.write_bytes(original)
        result = subprocess.run([interpreter, "-I", "-B", str(script), str(scratch)],
                                capture_output=True, text=True, timeout=15, check=False)
        assert result.returncode == 0, result.stderr
        assert "ARMED_FULL_PLUGIN_EQUALITY_AND_PINNED_IMPORTS_PASSED" in result.stdout
        assert "QUANT_S5_RUNTIME_PROBE_UNVERIFIED EXECUTED_PLUGIN_CODE_MISMATCH" in result.stderr
        print(result.stdout.strip())
