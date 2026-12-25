"""Fail-closed content-addressed cache key and AuthorizedCacheGate."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .scope import (
    DEV_CUTOFF_MS,
    CacheAuthorizationError,
    ConsumedDevScope,
    HoldoutBoundaryError,
    _check_lexical,
    assert_safe_dev_path,
)


def compute_panel_cache_key(
    scope: ConsumedDevScope,
    *,
    manifest_sha256: str,
    schema_digest: str,
    rules_digest: str,
    code_digest: str,
    clocks: Sequence[str],
    availability_policy: str = "strict_lt_wall",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic SHA-256 cache key binding tier, universe, range, digests, clocks, and code."""
    payload: dict[str, Any] = {
        "scope": asdict(scope),
        "manifest_sha256": str(manifest_sha256),
        "schema_digest": str(schema_digest),
        "rules_digest": str(rules_digest),
        "code_digest": str(code_digest),
        "clocks": list(clocks),
        "availability_policy": str(availability_policy),
    }
    if extra is not None:
        payload["extra"] = dict(extra)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AuthorizedCacheGate:
    """Fail-closed cache gate enforcing identical pre-open scope/wall/digest checks on cache hits."""

    def __init__(
        self,
        cache_root: Path | str,
        *,
        manifest_sha256: str,
        schema_digest: str,
        rules_digest: str,
        code_digest: str,
    ) -> None:
        self.cache_root = assert_safe_dev_path(cache_root)
        self.manifest_sha256 = str(manifest_sha256)
        self.schema_digest = str(schema_digest)
        self.rules_digest = str(rules_digest)
        self.code_digest = str(code_digest)

    def _authorize_pre_open(
        self,
        cache_path: Path | str,
        *,
        scope: ConsumedDevScope | None,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> Path:
        if scope is None:
            raise CacheAuthorizationError("Cache access requires an explicit ConsumedDevScope")
        if str(availability_policy) != "strict_lt_wall":
            raise CacheAuthorizationError(
                f"Forbidden cache availability_policy={availability_policy!r}; require 'strict_lt_wall'"
            )
        if not bool(scope.strict_partition_avail_lt_wall):
            raise CacheAuthorizationError(
                "Forbidden permissive scope (strict_partition_avail_lt_wall=False) on cache access"
            )
        if extra is not None:
            for k in ("max_ts_ms", "max_available_ms"):
                if k in extra and extra[k] is not None and int(extra[k]) >= DEV_CUTOFF_MS:
                    raise HoldoutBoundaryError(
                        f"Cache metadata {k}={extra[k]} violates strict < W={DEV_CUTOFF_MS}"
                    )
        safe = assert_safe_dev_path(cache_path)
        root_str = str(self.cache_root)
        safe_str = str(safe)
        try:
            contained = os.path.commonpath([safe_str, root_str]) == root_str
        except ValueError:
            contained = False
        if not contained or safe_str == root_str:
            raise CacheAuthorizationError(
                f"Cache path '{safe_str}' escapes authorized cache_root '{root_str}'"
            )
        recomputed = compute_panel_cache_key(
            scope,
            manifest_sha256=self.manifest_sha256,
            schema_digest=self.schema_digest,
            rules_digest=self.rules_digest,
            code_digest=self.code_digest,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        if str(expected_key) != recomputed:
            raise CacheAuthorizationError(
                f"Cache key mismatch (possible cache bypass): provided={expected_key} "
                f"expected={recomputed}"
            )
        if recomputed not in safe.name:
            raise CacheAuthorizationError(
                f"Cache filename '{safe.name}' is not bound to authorized key '{recomputed}'"
            )
        return safe

    def write_json(
        self,
        cache_path: Path | str,
        payload: dict[str, Any],
        *,
        scope: ConsumedDevScope,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> Path:
        safe = self._authorize_pre_open(
            cache_path,
            scope=scope,
            expected_key=expected_key,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        envelope = {
            "cache_key": expected_key,
            "scope_digest": scope.scope_digest(),
            "availability_policy": "strict_lt_wall",
            "manifest_sha256": self.manifest_sha256,
            "schema_digest": self.schema_digest,
            "rules_digest": self.rules_digest,
            "code_digest": self.code_digest,
            "payload_sha256": body_sha,
            "payload": payload,
        }
        safe.parent.mkdir(parents=True, exist_ok=True)
        tmp = safe.with_name(f".{safe.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")
        os.replace(tmp, safe)
        return safe

    def read_json(
        self,
        cache_path: Path | str,
        *,
        scope: ConsumedDevScope | None,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe = self._authorize_pre_open(
            cache_path,
            scope=scope,
            expected_key=expected_key,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        assert scope is not None
        real = os.path.realpath(str(safe))
        _check_lexical(real)
        real_root = os.path.realpath(str(self.cache_root))
        try:
            real_contained = os.path.commonpath([real, real_root]) == real_root
        except ValueError:
            real_contained = False
        if not real_contained or real == real_root:
            raise CacheAuthorizationError(
                f"Cache symlink escape outside authorized cache_root: {safe} -> {real}"
            )
        if not safe.is_file():
            raise FileNotFoundError(f"Authorized cache miss: {safe}")
        envelope = json.loads(safe.read_text(encoding="utf-8"))
        if envelope.get("cache_key") != expected_key:
            raise CacheAuthorizationError("Cache envelope key mismatch")
        if envelope.get("availability_policy") != "strict_lt_wall":
            raise CacheAuthorizationError("Cache envelope availability_policy mismatch")
        if envelope.get("scope_digest") != scope.scope_digest():
            raise CacheAuthorizationError("Cache envelope scope_digest mismatch")
        if envelope.get("manifest_sha256") != self.manifest_sha256:
            raise CacheAuthorizationError("Cache envelope manifest_sha256 mismatch")
        if envelope.get("schema_digest") != self.schema_digest:
            raise CacheAuthorizationError("Cache envelope schema_digest mismatch")
        if envelope.get("rules_digest") != self.rules_digest:
            raise CacheAuthorizationError("Cache envelope rules_digest mismatch")
        if envelope.get("code_digest") != self.code_digest:
            raise CacheAuthorizationError("Cache envelope code_digest mismatch")
        payload = envelope.get("payload")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != envelope.get("payload_sha256"):
            raise CacheAuthorizationError("Cache payload checksum mismatch")
        return payload
