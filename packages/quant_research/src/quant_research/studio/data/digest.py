"""Stable digest and fail-closed byte-stream admission for cache and evidence bindings."""

import hashlib
import json
from pathlib import Path


def _is_sha256_hex(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def reject_json_constant(token: str):
    """Fail-closed json.loads parse_constant hook rejecting NaN/Infinity/-Infinity."""
    raise ValueError(f"non-standard JSON constant rejected: {token!r}")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def read_verified_bytes(root: Path, pattern: str, name: str, expected_sha256: str) -> bytes:
    """Authenticate a single non-symlink file's actual byte stream before returning it."""
    if not _is_sha256_hex(expected_sha256):
        raise ValueError(f"invalid expected sha256 for {name!r}")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError(f"unsafe input filename: {name!r}")
    root_abs = Path(root).absolute()
    if root_abs.is_symlink() or root_abs.resolve() != root_abs or not root_abs.is_dir():
        raise ValueError(f"unsafe or missing input root: {root}")
    path = root_abs / name
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError(f"missing, symlinked, or unsafe input: {name}")
    matches = sorted(root_abs.glob(pattern))
    if matches != [path]:
        raise ValueError(f"ambiguous or missing input matching {pattern!r} for {name}")
    data = path.read_bytes()
    actual = sha256_bytes(data)
    if actual != expected_sha256:
        raise ValueError(f"sha256 mismatch for {name}: actual={actual[:16]} expected={expected_sha256[:16]}")
    return data


def admit_cached_job(path: Path, expected_binding: dict) -> dict | None:
    """Return cached job payload only if it is a non-symlink with an exact binding match."""
    p = Path(path).absolute()
    if p.is_symlink():
        raise ValueError(f"symlinked cached job rejected: {p}")
    if not p.exists():
        return None
    if p.resolve() != p or not p.is_file():
        raise ValueError(f"unsafe cached job path rejected: {p}")
    if not isinstance(expected_binding, dict) or not expected_binding:
        raise ValueError("expected_binding must be a non-empty dict")
    doc = json.loads(p.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
    if not isinstance(doc, dict) or not isinstance(doc.get("binding"), dict):
        raise ValueError(f"unbound cached job rejected: {p.name}")  # noqa: TRY004
    actual_binding = doc["binding"]
    if sha256_json(actual_binding) != sha256_json(expected_binding):
        raise ValueError(f"cached job binding drift rejected: {p.name}")
    return doc
