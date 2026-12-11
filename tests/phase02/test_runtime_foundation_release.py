"""Offline package-set compatibility and rejection witnesses."""
import hashlib
import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSION = "1.3.0"


@pytest.fixture
def preflight():
    spec = importlib.util.spec_from_file_location(
        "runtime_foundation_preflight", ROOT / "infrastructure/s6-radar/preflight_radar.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def manifest(preflight):
    wheels, pins = {}, {}
    for dist in preflight.RUNTIME_DISTRIBUTIONS:
        stem = dist.replace("-", "_")
        metadata = f"{stem}-{VERSION}.dist-info/"
        payload = {stem + "/__init__.py": "a" * 64, metadata + "METADATA": "b" * 64}
        if stem == "quant_runtime":
            payload.update({stem + "/config.py": "c" * 64, stem + "/paths.py": "d" * 64,
                            metadata + "WHEEL": "e" * 64, metadata + "top_level.txt": "f" * 64})
        wheels[f"{stem}-{VERSION}-py3-none-any.whl"] = {
            "sha256": "1" * 64, "zip_record_sha256": "2" * 64,
            "zip_record_entries": len(payload) + 1, "payload_sha256": payload,
        }
        pins.update(payload)
    sums = "".join(f"{wheels[name]['sha256']}  {name}\n" for name in sorted(wheels))
    return {"schema": preflight.RELEASE_SCHEMA, "release_version": VERSION,
            "release_profile": "V15_CORE_4PKG_SINGLE_HEAD",
            "distribution_set_version": 3, "wheels": wheels, "python_payloads": pins,
            "wheel_sha256sums_sha256": hashlib.sha256(sums.encode()).hexdigest()}


def write(tmp_path, doc):
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(doc))
    p.chmod(0o600)
    return p


def test_legacy_envelope_and_four_wheel_pin(preflight, tmp_path):
    import os

    doc = manifest(preflight)
    p = write(tmp_path, doc)
    assert preflight._runtime_manifest_pin(p, VERSION, os.getuid()) == hashlib.sha256(
        p.read_bytes()
    ).hexdigest()
    legacy = {"schema": preflight.RELEASE_SCHEMA, "release_version": VERSION}
    assert preflight._runtime_manifest_pin(write(tmp_path, legacy), VERSION, os.getuid()) is None


@pytest.mark.parametrize("case", [
    "missing_wheel", "extra_wheel", "wrong_profile", "missing_marker", "unknown_marker", "bool_marker", "wrong_version",
    "wrong_hash", "wrong_index", "missing_pin", "missing_runtime_module", "traversal",
])
def test_invalid_four_wheel_contract(preflight, tmp_path, case):
    import os

    doc = manifest(preflight)
    runtime_name = f"quant_runtime-{VERSION}-py3-none-any.whl"
    runtime = doc["wheels"][runtime_name]
    if case == "missing_wheel":
        del doc["wheels"][runtime_name]
    elif case == "extra_wheel":
        doc["wheels"][f"quant_research-{VERSION}-py3-none-any.whl"] = runtime
    elif case == "wrong_profile":
        doc["release_profile"] = "V15_CORE_SINGLE_HEAD"
    elif case == "missing_marker":
        del doc["distribution_set_version"]
    elif case == "unknown_marker":
        doc["distribution_set_version"] = 99
    elif case == "bool_marker":
        doc["distribution_set_version"] = True
    elif case == "wrong_version":
        doc["release_version"] = "1.2.0"
    elif case == "wrong_hash":
        runtime["sha256"] = "bad"
    elif case == "wrong_index":
        doc["wheel_sha256sums_sha256"] = "0" * 64
    elif case == "missing_pin":
        del doc["python_payloads"]["quant_runtime/__init__.py"]
    elif case == "missing_runtime_module":
        del runtime["payload_sha256"]["quant_runtime/config.py"]
        del doc["python_payloads"]["quant_runtime/config.py"]
        runtime["zip_record_entries"] -= 1
    elif case == "traversal":
        runtime["payload_sha256"]["quant_runtime/../other"] = "a" * 64
        doc["python_payloads"]["quant_runtime/../other"] = "a" * 64
        runtime["zip_record_entries"] += 1
    with pytest.raises(ValueError):
        preflight._runtime_manifest_pin(write(tmp_path, doc), VERSION, os.getuid())


@pytest.mark.parametrize("mode", ["legacy", "four", "missing", "wrong", "import_drift"])
def test_distribution_probe(preflight, tmp_path, mode):
    executable = tmp_path / "bin/python"
    executable.parent.mkdir()
    executable.touch()
    executable.chmod(0o700)
    dists = dict.fromkeys(
        preflight.RUNTIME_DISTRIBUTIONS if mode != "legacy" else preflight.LEGACY_DISTRIBUTIONS, VERSION
    )
    runtime = mode != "legacy"
    if mode == "missing":
        del dists["quant-runtime"]
    elif mode == "wrong":
        dists["quant-runtime"] = "1.2.0"

    def runner(args):
        assert ("import quant_runtime" in args[-1]) == runtime
        payload = {"distributions": dists, "bridge_version": VERSION}
        if runtime:
            payload["runtime_version"] = VERSION if mode != "import_drift" else "1.2.0"
        return CompletedProcess(args, 0, json.dumps(payload), "")

    result = preflight._check_cli_versions(
        tmp_path, VERSION, runner=runner, runtime_foundation=runtime
    )
    assert (result["status"] == "PASS") == (mode in ("legacy", "four"))
