"""Stable digest and fail-closed byte-stream admission for cache and evidence bindings."""

import hashlib
import json
import os
import stat
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

_VERIFIED_DIGEST_CACHE_MAXSIZE = 128
_FULL_SAMPLE_LIMIT_BYTES = 12_288
_RACY_GUARD_LIMIT_BYTES = 262_144
_RACY_GUARD_NS = 50_000_000  # 50 ms guard against same-tick in-place overwrite

_VERIFIED_DIGEST_LOCK = threading.RLock()
_VERIFIED_DIGEST_CACHE: OrderedDict[tuple[Any, ...], str] = OrderedDict()
_VERIFIED_DIGEST_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_verified_digest_cache() -> None:
    """Clear the bounded verified file-digest LRU cache and reset hit/miss counters."""
    with _VERIFIED_DIGEST_LOCK:
        _VERIFIED_DIGEST_CACHE.clear()
        _VERIFIED_DIGEST_STATS["hits"] = 0
        _VERIFIED_DIGEST_STATS["misses"] = 0


def verified_digest_cache_info() -> dict[str, int]:
    """Return a snapshot of verified file-digest cache counters and occupancy."""
    with _VERIFIED_DIGEST_LOCK:
        return {
            "hits": _VERIFIED_DIGEST_STATS["hits"],
            "misses": _VERIFIED_DIGEST_STATS["misses"],
            "currsize": len(_VERIFIED_DIGEST_CACHE),
            "maxsize": _VERIFIED_DIGEST_CACHE_MAXSIZE,
        }


def _sample_digest(data: bytes) -> bytes:
    """Fast boundary+midpoint content sample digest (100% coverage for <= 12 KiB files)."""
    n = len(data)
    if n <= _FULL_SAMPLE_LIMIT_BYTES:
        return hashlib.blake2b(data, digest_size=32).digest()
    mid = (n - 4096) // 2
    h = hashlib.blake2b(digest_size=32)
    h.update(data[:4096])
    h.update(data[mid : mid + 4096])
    h.update(data[-4096:])
    return h.digest()


def _stat_tuple(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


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

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        raise ValueError(f"missing, symlinked, or unsafe input: {name}") from exc

    try:
        st1 = os.fstat(fd)
        if not stat.S_ISREG(st1.st_mode):
            raise ValueError(f"missing, symlinked, or unsafe input: {name}")
    except BaseException:
        os.close(fd)
        raise

    with os.fdopen(fd, "rb") as f:
        data = f.read()
        st2 = os.fstat(f.fileno())

    stat_sig = _stat_tuple(st1)
    can_cache = stat_sig == _stat_tuple(st2) and len(data) == st1.st_size
    if (
        can_cache
        and _FULL_SAMPLE_LIMIT_BYTES < len(data) <= _RACY_GUARD_LIMIT_BYTES
        and (time.time_ns() - max(st1.st_mtime_ns, st1.st_ctime_ns)) < _RACY_GUARD_NS
    ):
        can_cache = False

    if can_cache:
        cache_key = (str(path), *stat_sig, _sample_digest(data))
        with _VERIFIED_DIGEST_LOCK:
            cached = _VERIFIED_DIGEST_CACHE.get(cache_key)
            if cached is not None:
                _VERIFIED_DIGEST_CACHE.move_to_end(cache_key)
                _VERIFIED_DIGEST_STATS["hits"] += 1
                actual = cached
            else:
                actual = None
        if actual is None:
            actual = sha256_bytes(data)
            with _VERIFIED_DIGEST_LOCK:
                _VERIFIED_DIGEST_STATS["misses"] += 1
                _VERIFIED_DIGEST_CACHE[cache_key] = actual
                _VERIFIED_DIGEST_CACHE.move_to_end(cache_key)
                while len(_VERIFIED_DIGEST_CACHE) > _VERIFIED_DIGEST_CACHE_MAXSIZE:
                    _VERIFIED_DIGEST_CACHE.popitem(last=False)
    else:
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
