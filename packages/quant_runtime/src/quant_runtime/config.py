"""Strict parsing of the infrastructure-only runtime configuration."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

SCHEMA = "QUANT_RUNTIME_CONFIG_V1"
_FIELDS = frozenset({"schema", "profile", "environment", "paths", "credentials_mode"})
_LEGACY_PATHS = frozenset({
    "app", "config", "operator", "radar", "workspace", "delivery", "cache",
    "logs", "run", "python_env", "public_history",
})
_PROFILE_PATHS = {
    "legacy": _LEGACY_PATHS,
    "linux_standard": frozenset({"root"}),
    "wsl2": frozenset(),
}
_CREDENTIAL_MODES = {
    "legacy": "systemd_load_credential",
    "linux_standard": "systemd_load_credential",
    "wsl2": "private_directory",
}


class RuntimeConfigError(ValueError):
    """Invalid runtime configuration or filesystem layout."""


def _absolute(value, *, allow_root=False):
    if type(value) is str and value.startswith("/") and not value.startswith("//"):
        parts = value[1:].split("/")
        if value == "/" and allow_root:
            return Path(value)
        if (all(part not in ("", ".", "..") for part in parts)
                and "\\" not in value and not any(ord(char) < 32 for char in value)):
            return Path(value)
    raise RuntimeConfigError("runtime paths must be normalized absolute POSIX paths")


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RuntimeConfigError("runtime configuration contains duplicate fields")
    return result


def _reject_constant(_value):
    raise RuntimeConfigError("runtime configuration contains a non-JSON constant")


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    schema: str
    profile: str
    environment: str
    paths: Mapping[str, Path] = field(repr=False)
    credentials_mode: str

    @classmethod
    def from_mapping(cls, mapping: Mapping) -> "RuntimeConfig":
        if not isinstance(mapping, Mapping) or mapping.keys() != _FIELDS:
            raise RuntimeConfigError("runtime configuration fields are missing or unsupported")
        if mapping["schema"] != SCHEMA:
            raise RuntimeConfigError("unsupported runtime configuration schema")
        profile = mapping["profile"]
        if type(profile) is not str or profile not in _PROFILE_PATHS:
            raise RuntimeConfigError("unsupported runtime profile")
        environment = mapping["environment"]
        if type(environment) is not str or environment not in (
            "production", "development", "test", "sandbox",
        ):
            raise RuntimeConfigError("unsupported runtime environment")
        mode = mapping["credentials_mode"]
        if mode != _CREDENTIAL_MODES[profile]:
            raise RuntimeConfigError("unsupported credential mode for runtime profile")
        raw_paths = mapping["paths"]
        if (not isinstance(raw_paths, Mapping) or not raw_paths.keys() <= _PROFILE_PATHS[profile]
                or (profile == "legacy" and raw_paths.keys() != _LEGACY_PATHS)):
            raise RuntimeConfigError("runtime path fields are missing or unsupported for profile")
        paths = {
            key: _absolute(value, allow_root=key == "root")
            for key, value in raw_paths.items()
        }
        return cls(SCHEMA, profile, environment, MappingProxyType(paths), _CREDENTIAL_MODES[profile])

    @classmethod
    def from_file(cls, path: str | Path) -> "RuntimeConfig":
        try:
            with Path(path).open(encoding="utf-8") as stream:
                mapping = json.load(stream, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
            raise RuntimeConfigError("runtime configuration could not be read as JSON") from None
        return cls.from_mapping(mapping)
