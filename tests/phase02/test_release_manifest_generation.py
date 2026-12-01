import importlib.util
import json
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/qa/generate_release_manifest.py"
spec = importlib.util.spec_from_file_location("generate_release_manifest", SCRIPT)
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)


def test_canonical_manifest_bytes_and_duplicate_keys():
    first = {"wheels": {"b": "2", "a": "1"}, "release_version": "1.0.0rc3"}
    second = {"release_version": "1.0.0rc3", "wheels": {"a": "1", "b": "2"}}
    raw = b'{"release_version":"1.0.0rc3","wheels":{"a":"1","b":"2"}}\n'
    assert generator.canonical_json(first) == generator.canonical_json(second) == raw
    with pytest.raises(ValueError, match="duplicate JSON"):
        json.loads(b'{"wheels":{"a":"1","a":"2"}}', object_pairs_hook=generator._unique)


@pytest.mark.parametrize("case", ["ok", "duplicate_zip", "wrong_source", "version", "name", "missing_zip",
                                  "extra_zip", "escape_zip", "duplicate_row", "bad_hash", "bad_size",
                                  "installed_drift", "install_escape", "extra_installed", "wrong_wheel_link"])
def test_wheel_and_install_verification(tmp_path, case):
    package = "quant_transport"
    root = f"{package}-{generator.VERSION}.dist-info"
    wheel_path = tmp_path / f"{package}-{generator.VERSION}-py3-none-any.whl"
    venv = tmp_path / "venv"
    site = venv / "lib/python3.12/site-packages"
    source = {package + "/__init__.py": b'__version__ = "1.0.0rc3"\n'}
    project = {"name": "quant-transport", "version": "1.0.0rc3", "requires-python": ">=3.11"}
    record = root + "/RECORD"
    packed = source | {
        root + "/METADATA": b"Metadata-Version: 2.1\nName: quant-transport\nVersion: 1.0.0rc3\nRequires-Python: >=3.11\n",
        root + "/top_level.txt": b"quant_transport\n",
        root + "/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if case == "wrong_source":
        packed[next(iter(source))] = b"# changed"
    elif case == "version":
        packed[root + "/METADATA"] += b"Version: 1.0.0rc2\n"
    elif case == "name":
        packed[root + "/METADATA"] = packed[root + "/METADATA"].replace(b"quant-transport", b"quant-core")
    elif case == "missing_zip":
        del packed[root + "/WHEEL"]
    elif case == "extra_zip":
        packed[package + "/unexpected.py"] = b"unexpected"
    elif case == "escape_zip":
        packed[package + "/../unexpected.py"] = b"escape"

    def make_record(mapping):
        return "".join(f"{name},sha256={urlsafe_b64encode(sha256(raw).digest()).decode().rstrip('=')},{len(raw)}\n"
                       for name, raw in sorted(mapping.items())).encode() + f"{record},,\n".encode()

    rows = make_record(packed)
    if case == "duplicate_row":
        rows += rows.splitlines(keepends=True)[0]
    elif case == "bad_hash":
        rows = rows.replace(b"sha256=", b"sha256=0", 1)
    elif case == "bad_size":
        lines = rows.splitlines(keepends=True)
        lines[0] = lines[0].rsplit(b",", 1)[0] + b",0\n"
        rows = b"".join(lines)
    with ZipFile(wheel_path, "w") as wheel:
        for name, raw in packed.items():
            wheel.writestr(name, raw)
        wheel.writestr(record, rows)
        if case == "duplicate_zip":
            with pytest.warns(UserWarning, match="Duplicate name"):
                wheel.writestr(record, rows)

    wheel_digest = sha256(wheel_path.read_bytes()).hexdigest()
    direct = {"url": wheel_path.as_uri(),
              "archive_info": {"hash": "sha256=" + wheel_digest, "hashes": {"sha256": wheel_digest}}}
    if case == "wrong_wheel_link":
        direct["url"] = (tmp_path / "other.whl").as_uri()
    installed = packed | {root + "/INSTALLER": b"pip\n", root + "/REQUESTED": b"",
                          root + "/direct_url.json": json.dumps(direct).encode()}
    installed_rows = make_record(installed)
    if case == "installed_drift":
        installed[root + "/METADATA"] += b"\n"
    elif case == "install_escape":
        installed_rows += b"../../../bin/unexpected,sha256=xyz,2\n"
    elif case == "extra_installed":
        installed[package + "/extra.pyc"] = b"unverified"
    for name, raw in (installed | {record: installed_rows}).items():
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    args = (wheel_path, package, source, project, site, venv)
    if case == "ok":
        identity, receipt = generator.verify_wheel(*args)
        assert identity["sha256"] == wheel_digest
        assert set(identity["payload_sha256"]) == set(packed)
        assert receipt["installed_record_sha256"] == sha256(installed_rows).hexdigest()
        assert record not in identity["payload_sha256"]
    else:
        with pytest.raises(ValueError):
            generator.verify_wheel(*args)
