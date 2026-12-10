"""Run one approved Market Structure Radar scan and deliver only its cards."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import importlib.util
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import sysconfig
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Sequence


def load_sibling(name):
    """Load a peer script from the pinned deployment directory under Python -I."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolve_runtime_defaults(runtime_config_path: str | None = None) -> tuple[Path, Path, Path, str]:
    cfg_path = runtime_config_path or os.environ.get("QUANT_RUNTIME_CONFIG")
    if cfg_path:
        from quant_runtime import RuntimeConfig, RuntimePaths

        paths = RuntimePaths.from_config(RuntimeConfig.from_file(cfg_path))
        return (
            paths.policies / "owner-approved",
            paths.operator / "config.json",
            paths.python_env / "bin",
            str(paths.operator),
        )
    return (
        Path("/etc/quant-s6-radar/owner-approved"),
        Path("/root/.quant-v080/config.json"),
        Path("/root/.quant-v080-venv/bin"),
        "/root/.quant-v080",
    )


APPROVAL, CONFIG, BIN, STATE = _resolve_runtime_defaults()
STAGE = "S3_PLAN_A"

EXPECTED_APPROVAL_UID = 0
MAX_JSON_BYTES = 16_384
APPROVAL_SCHEMA = "QUANT_S6_OWNER_APPROVAL_V1"
MAX_RECURRENCE = timedelta(days=365)
RECURRING_SCHEMA = "QUANT_S5_OWNER_RECURRENCE_V2"
RECURRING_APPROVAL = APPROVAL.with_name("owner-recurrence-v2.json")
RELEASE_MANIFEST = APPROVAL.with_name("RELEASE_MANIFEST.json")
if os.environ.get("QUANT_RUNTIME_CONFIG"):
    from quant_runtime import RuntimePaths

    _paths = RuntimePaths.configured()
    if _paths.profile != "legacy":
        _release = Path(__file__).resolve().parent
        RELEASE_MANIFEST = _release / "RELEASE_MANIFEST.json"
        RECURRING_APPROVAL = _paths.policies / "releases" / _release.parent.name / RECURRING_APPROVAL.name
RECURRING_KEYS = {"policy", "normal_minutes", "active_minutes", "summary_hours", "daily_limits",
                  "release_manifest_sha256", "feishu_config_sha256"}
CADENCE_V2 = "15m-5m"
RECURRING_CADENCES = {CADENCE_V2: (15, 5), "15m-15m": (15, 15), "30m-30m": (30, 30)}
EXPECTED_SERVICE_UNIT = "quant-s6-radar.service"
CADENCE_ONCALENDAR = {
    "4h": "*-*-* 00/4:05:00 UTC",
    "1h": "*-*-* *:05:00 UTC",
    **{key: f"*-*-* *:00/{active}:15 UTC" for key, (_, active) in RECURRING_CADENCES.items()},
}
ONCALENDAR_TO_CADENCE = {schedule: key for key, schedule in CADENCE_ONCALENDAR.items()}
ALLOWED_CADENCES = frozenset(CADENCE_ONCALENDAR)
FORBIDDEN_TIMER_DIRECTIVES = frozenset({
    "OnActiveSec",
    "OnBootSec",
    "OnStartupSec",
    "OnUnitActiveSec",
    "OnUnitInactiveSec",
    "OnClockChange",
    "OnTimezoneChange",
})
_FORBIDDEN_TIMER_DIRECTIVES_LOWER = frozenset(name.lower() for name in FORBIDDEN_TIMER_DIRECTIVES)
INSTALLED_SYSTEMD_UNIT_DIRS = (
    Path("/etc/systemd/system"),
    Path("/run/systemd/system"),
    Path("/usr/lib/systemd/system"),
    Path("/lib/systemd/system"),
)
SYSTEMD_TIMER_PROPERTIES = (
    "LoadState",
    "FragmentPath",
    "DropInPaths",
    "NeedDaemonReload",
    "TimersCalendar",
    "TimersMonotonic",
    "Unit",
)
TIMERS_CALENDAR_ENTRY_RE = re.compile(
    r"^\{\s*OnCalendar=(?P<expr>[^;{}]+?)\s*;\s*next_elapse=(?P<next>[^{};]+?)\s*\}$"
)
REQUIRED_APPROVAL_KEYS = frozenset({
    "cadence",
    "approved_destination",
    "config_sha256",
    "valid_from_utc",
    "valid_until_utc",
    "revoked",
})
OPTIONAL_APPROVAL_KEYS = frozenset({"schema", "approved_by", "approved_at_utc", "note"})
CONFIG_KEYS = frozenset({"transport_profile", "funding_weight_policy", "budget"})
OPTIONAL_CONFIG_KEYS = frozenset({"symbols", "event_bus", "event_advisory", "layer2", "owner_advisory", "client05_callback"})


CARD_ID = re.compile(r"[0-9a-f]{64}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
DESTINATION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
FORBIDDEN_ENV_KEYS = frozenset({
    "QUANT_LIVE",
    "B5_ENABLED",
    "QUANT_YES",
    "SSLKEYLOGFILE",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_LIVE_API_KEY",
    "BINANCE_LIVE_API_SECRET",
    "BINANCE_MAINNET_API_KEY",
    "BINANCE_MAINNET_API_SECRET",
    "BINANCE_PRIVATE_KEY",
})
_SECRET_PREFIXES = ("cli_", "sk-", "t-")
_SECRET_SUBSTRINGS = ("secret", "token", "bearer", "password", "apikey", "api_key")


class ApprovalError(RuntimeError):
    """Raised when the Stage 4B Owner approval record fails validation."""


class PartialDeliveryError(RuntimeError):
    """Raised when card delivery stops fail-closed mid-batch without retrying."""

    def __init__(
        self,
        *,
        failed_card_id: str,
        delivered_card_ids: tuple[str, ...],
        unattempted_card_ids: tuple[str, ...],
        reason: str,
    ) -> None:
        self.failed_card_id = failed_card_id
        self.delivered_card_ids = delivered_card_ids
        self.unattempted_card_ids = unattempted_card_ids
        self.reason = reason
        super().__init__(
            f"Delivery was not acknowledged for card {failed_card_id} ({reason}). "
            f"Delivered={len(delivered_card_ids)} {list(delivered_card_ids)}, "
            f"unattempted={len(unattempted_card_ids)} {list(unattempted_card_ids)}. "
            "Review bridge_outbox.sqlite before any manual action; never clear the outbox."
        )


@dataclass(frozen=True)
class ApprovalRecord:
    """Validated Stage 4B Owner authorization record."""

    cadence: str
    approved_destination: str
    config_sha256: str
    valid_from_utc: datetime
    valid_until_utc: datetime
    revoked: bool
    daily_limits: tuple[int, int, int] | None = None
    release_manifest_sha256: str | None = None
    feishu_config_sha256: str | None = None


def _reject_constant(token: str) -> None:
    raise ValueError(f"Non-standard JSON constant {token!r} is forbidden")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key {key!r}")
        out[key] = value
    return out


def _parse_strict_json(raw: bytes, label: str) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{label} is not valid strict JSON: {exc}") from exc
    if type(data) is not dict:
        raise ValueError(f"{label} must be a JSON object")
    return data


def _open_parent_dir_nofollow(parent: Path) -> int:
    abs_parent = Path(os.path.abspath(parent))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in abs_parent.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise


def _read_regular_file_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int = MAX_JSON_BYTES,
    check_owner_uid: int | None = None,
    forbid_group_world_write: bool = False,
    require_owner_only_mode: bool = False,
) -> bytes:
    abs_path = Path(os.path.abspath(path))
    parent_fd = _open_parent_dir_nofollow(abs_path.parent)
    try:
        parent_st = os.fstat(parent_fd)
        if check_owner_uid is not None and parent_st.st_uid != check_owner_uid:
            raise PermissionError(
                f"{label} parent directory owner uid {parent_st.st_uid} != expected {check_owner_uid}"
            )
        if forbid_group_world_write and (stat.S_IMODE(parent_st.st_mode) & 0o022) != 0:
            raise PermissionError(
                f"{label} parent directory permissions {oct(stat.S_IMODE(parent_st.st_mode))} "
                "must not be group- or world-writable"
            )
        fd = os.open(
            abs_path.name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
    finally:
        with suppress(OSError):
            os.close(parent_fd)

    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise PermissionError(f"{label} must be a regular file")
        if before.st_nlink != 1:
            raise PermissionError(f"{label} must have a single hard link")
        if check_owner_uid is not None and before.st_uid != check_owner_uid:
            raise PermissionError(
                f"{label} owner uid {before.st_uid} != expected {check_owner_uid}"
            )
        mode = stat.S_IMODE(before.st_mode)
        if forbid_group_world_write and ((mode & 0o022) != 0 or (mode & 0o111) != 0):
            raise PermissionError(
                f"{label} permissions {oct(mode)} must not be group/world-writable or executable"
            )
        if require_owner_only_mode and mode != 0o600:
            raise PermissionError(f"{label} permissions {oct(mode)} must be 0o600")
        data = stream.read(max_bytes + 1)
        after = os.fstat(stream.fileno())
        if len(data) == 0:
            raise ValueError(f"{label} is empty")
        if len(data) > max_bytes:
            raise ValueError(f"{label} exceeds {max_bytes} bytes")
        if (
            len(data) != before.st_size
            or before.st_ctime_ns != after.st_ctime_ns
            or after.st_nlink != 1
        ):
            raise RuntimeError(f"{label} changed concurrently while reading")
        return data


def _parse_utc_iso8601(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise ApprovalError(f"Approval field {field} must be a non-empty UTC ISO-8601 string")
    if not (value.endswith("Z") or value.endswith("+00:00")):
        raise ApprovalError(f"Approval field {field} must specify UTC ('Z' or '+00:00')")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ApprovalError(f"Approval field {field} is not valid ISO-8601: {exc}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ApprovalError(f"Approval field {field} must resolve to UTC offset 0")
    return parsed.astimezone(timezone.utc)


def _default_systemd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def is_installed_systemd_timer_path(timer_unit_path: Path) -> bool:
    """Return True when the timer path resides inside a live systemd unit directory."""
    abs_parent = Path(os.path.abspath(timer_unit_path)).parent
    real_parent = Path(os.path.realpath(timer_unit_path)).parent
    return abs_parent in INSTALLED_SYSTEMD_UNIT_DIRS or real_parent in INSTALLED_SYSTEMD_UNIT_DIRS


def should_verify_systemd_timer(timer_unit_path: Path, verify_systemd_timer: bool | None) -> bool:
    """Decide whether loaded systemd timer verification must run for a timer path."""
    if verify_systemd_timer is None:
        return is_installed_systemd_timer_path(timer_unit_path)
    return bool(verify_systemd_timer)


def _check_timer_dropin_dirs(timer_unit_path: Path) -> None:
    """Reject any adjacent or system-wide systemd drop-in directory for the timer unit."""
    abs_path = Path(os.path.abspath(timer_unit_path))
    dropin_name = f"{abs_path.name}.d"
    candidates = [abs_path.parent / dropin_name]
    if is_installed_systemd_timer_path(abs_path):
        for unit_dir in INSTALLED_SYSTEMD_UNIT_DIRS:
            candidate = unit_dir / dropin_name
            if candidate not in candidates:
                candidates.append(candidate)
    for candidate in candidates:
        if os.path.lexists(candidate):
            raise ApprovalError(f"Timer unit drop-in directory/override is forbidden: {candidate}")


def resolve_timer_cadence(
    timer_unit_path: Path,
    *,
    expected_service_unit: str = EXPECTED_SERVICE_UNIT,
) -> str:
    """Validate a calendar-only systemd timer unit and map its single OnCalendar to '4h' or '1h'."""
    try:
        raw = _read_regular_file_bytes(
            timer_unit_path,
            label="Timer unit",
            forbid_group_world_write=True,
        )
        text = raw.decode("utf-8")
    except (FileNotFoundError, OSError, PermissionError, UnicodeDecodeError, ValueError) as exc:
        raise ApprovalError(f"Timer unit invalid at {timer_unit_path}: {exc}") from exc

    _check_timer_dropin_dirs(timer_unit_path)

    section = None
    schedules: list[str] = []
    unit_targets: list[str] = []
    timer_directives: dict[str, list[str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == "Timer":
            if line.endswith("\\"):
                raise ApprovalError(
                    f"Timer unit {timer_unit_path} uses unsupported line continuation in [Timer]"
                )
            if "=" not in line:
                raise ApprovalError(
                    f"Timer unit {timer_unit_path} contains malformed line in [Timer]: {line!r}"
                )
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            key_lower = key.lower()
            timer_directives.setdefault(key, []).append(val)
            if key == "OnCalendar":
                schedules.append(val)
            elif (
                key_lower == "oncalendar"
                or key_lower in _FORBIDDEN_TIMER_DIRECTIVES_LOWER
                or key_lower.startswith("on")
            ):
                raise ApprovalError(
                    f"Timer unit {timer_unit_path} declares forbidden schedule directive {key!r}; "
                    "only a single approved OnCalendar= is allowed"
                )
            elif key == "Unit":
                unit_targets.append(val)
            elif key_lower == "unit":
                raise ApprovalError(
                    f"Timer unit {timer_unit_path} declares non-canonical Unit directive {key!r}"
                )

    if unit_targets and (len(unit_targets) != 1 or unit_targets[0] != expected_service_unit):
        raise ApprovalError(
            f"Timer unit {timer_unit_path} Unit={unit_targets!r} must target {expected_service_unit!r}"
        )

    if len(schedules) != 1:
        raise ApprovalError(
            f"Timer unit {timer_unit_path} must declare exactly one OnCalendar line, found {len(schedules)}"
        )
    schedule = schedules[0]
    if not schedule or "@" in schedule:
        raise ApprovalError(f"Timer unit {timer_unit_path} contains unrendered OnCalendar={schedule!r}")
    cadence = ONCALENDAR_TO_CADENCE.get(schedule)
    if cadence is None:
        raise ApprovalError(f"Timer unit {timer_unit_path} has unsupported OnCalendar={schedule!r}")
    if cadence in RECURRING_CADENCES and timer_directives != {
        "Unit": [expected_service_unit], "Persistent": ["false"], "AccuracySec": ["1s"],
        "RandomizedDelaySec": ["0"], "OnCalendar": [schedule],
    }:
        raise ApprovalError("V2 timer directives drifted")
    return cadence


def verify_loaded_systemd_timer(
    timer_unit_path: Path,
    *,
    expected_cadence: str,
    expected_service_unit: str = EXPECTED_SERVICE_UNIT,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Verify the live loaded systemd timer configuration matches the single approved calendar schedule."""
    if not isinstance(expected_cadence, str) or expected_cadence not in ALLOWED_CADENCES:
        raise ApprovalError(f"Expected cadence must be one of {sorted(ALLOWED_CADENCES)}")

    abs_timer = Path(os.path.abspath(timer_unit_path))
    unit_name = abs_timer.name
    if not unit_name.endswith(".timer"):
        raise ApprovalError(f"Systemd timer unit must end with '.timer': {timer_unit_path}")

    exec_runner = _default_systemd_runner if runner is None else runner
    properties = SYSTEMD_TIMER_PROPERTIES
    if expected_cadence in RECURRING_CADENCES:
        properties += ("Persistent", "AccuracyUSec", "RandomizedDelayUSec")
    cmd = [
        "systemctl",
        "show",
        unit_name,
        f"--property={','.join(properties)}",
    ]
    try:
        proc = exec_runner(cmd)
    except OSError as exc:
        raise ApprovalError(f"Failed to inspect systemd timer {unit_name}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise ApprovalError(f"systemctl show {unit_name} failed ({proc.returncode}): {detail}")

    props: dict[str, list[str]] = {}
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        if "=" not in raw_line:
            raise ApprovalError(f"Malformed systemctl show output for {unit_name}: {raw_line!r}")
        key, val = raw_line.split("=", 1)
        props.setdefault(key.strip(), []).append(val.strip())

    def _require_single(prop_name: str) -> str:
        values = props.get(prop_name)
        if not values or len(values) != 1:
            raise ApprovalError(
                f"Systemd timer {unit_name} property {prop_name} missing or ambiguous: {values!r}"
            )
        return values[0]

    load_state = _require_single("LoadState")
    if load_state != "loaded":
        raise ApprovalError(f"Systemd timer {unit_name} LoadState={load_state!r} != 'loaded'")

    need_reload = _require_single("NeedDaemonReload")
    if need_reload != "no":
        raise ApprovalError(
            f"Systemd timer {unit_name} NeedDaemonReload={need_reload!r}; run systemctl daemon-reload"
        )

    dropins = props.get("DropInPaths")
    if dropins is None or any(val != "" for val in dropins):
        raise ApprovalError(f"Systemd timer {unit_name} has forbidden DropInPaths={dropins!r}")

    mono_entries = [val for val in props.get("TimersMonotonic", []) if val]
    if mono_entries:
        raise ApprovalError(
            f"Systemd timer {unit_name} has forbidden monotonic timer triggers: {mono_entries!r}"
        )

    fragment_path = _require_single("FragmentPath")
    if (
        not fragment_path
        or not os.path.isabs(fragment_path)
        or Path(os.path.abspath(fragment_path)) != abs_timer
        or Path(os.path.realpath(fragment_path)) != Path(os.path.realpath(abs_timer))
    ):
        raise ApprovalError(
            f"Systemd timer {unit_name} FragmentPath={fragment_path!r} != expected {str(abs_timer)!r}"
        )

    unit_target = _require_single("Unit")
    if unit_target != expected_service_unit:
        raise ApprovalError(
            f"Systemd timer {unit_name} Unit={unit_target!r} != expected {expected_service_unit!r}"
        )

    cal_entries = [val for val in props.get("TimersCalendar", []) if val]
    if len(cal_entries) != 1:
        raise ApprovalError(
            f"Systemd timer {unit_name} must expose exactly one TimersCalendar entry, got {cal_entries!r}"
        )
    match = TIMERS_CALENDAR_ENTRY_RE.fullmatch(cal_entries[0])
    if match is None:
        raise ApprovalError(
            f"Systemd timer {unit_name} returned unparseable TimersCalendar={cal_entries[0]!r}"
        )
    expr = match.group("expr").strip()
    loaded_cadence = ONCALENDAR_TO_CADENCE.get(expr)
    if loaded_cadence is None:
        raise ApprovalError(
            f"Systemd timer {unit_name} has unsupported loaded OnCalendar={expr!r}"
        )
    if loaded_cadence != expected_cadence:
        raise ApprovalError(
            f"Systemd timer {unit_name} loaded cadence {loaded_cadence!r} ({expr!r}) "
            f"disagrees with expected cadence {expected_cadence!r}"
        )
    if expected_cadence in RECURRING_CADENCES and (
        _require_single("Persistent") != "no" or _require_single("AccuracyUSec") != "1s"
        or _require_single("RandomizedDelayUSec") != "0"
    ):
        raise ApprovalError("Loaded V2 timer timing or persistence drifted")
    return loaded_cadence


def valid_config_keys(config):
    return CONFIG_KEYS <= config.keys() <= CONFIG_KEYS | OPTIONAL_CONFIG_KEYS


def compute_config_sha256(
    config_path: Path | None = None,
    *,
    expected_uid: int | None = None,
) -> str:
    """Read the existing personal scan config read-only and return its SHA-256 hex digest."""
    target = CONFIG if config_path is None else config_path
    uid = os.geteuid() if expected_uid is None else expected_uid
    try:
        raw = _read_regular_file_bytes(
            target,
            label="Personal config",
            check_owner_uid=uid,
            forbid_group_world_write=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Personal config missing at {target}") from exc
    except (OSError, PermissionError, ValueError) as exc:
        raise RuntimeError(f"Personal config invalid at {target}: {exc}") from exc
    data = _parse_strict_json(raw, "Personal config")
    if not valid_config_keys(data):
        raise ValueError(
            f"Personal config must contain exact keys {sorted(CONFIG_KEYS)}, got {sorted(data.keys())}"
        )
    return hashlib.sha256(raw).hexdigest()


def check_environment() -> None:
    """Reject hostile runtime switches and mainnet credential environment variables."""
    for key, value in os.environ.items():
        if not value:
            continue
        upper = key.upper()
        if upper in FORBIDDEN_ENV_KEYS:
            raise RuntimeError(f"Forbidden environment variable is set: {upper}")


def validate_approval(
    *,
    approval_path: Path | None = None,
    config_path: Path | None = None,
    now: datetime | None = None,
    expected_uid: int | None = None,
    expected_cadence: str | None = None,
    timer_unit_path: Path | None = None,
    verify_systemd_timer: bool | None = None,
    expected_service_unit: str = EXPECTED_SERVICE_UNIT,
    release_manifest_path: Path = RELEASE_MANIFEST,
    systemd_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> ApprovalRecord:
    """Strictly validate the structured Stage 4B Owner approval JSON file."""
    if expected_cadence is not None and (
        not isinstance(expected_cadence, str) or expected_cadence not in ALLOWED_CADENCES
    ):
        raise ApprovalError(f"Expected cadence must be one of {sorted(ALLOWED_CADENCES)}")

    if verify_systemd_timer is True and timer_unit_path is None:
        raise ApprovalError("--verify-systemd-timer requires --timer-unit")

    timer_cadence = None
    if timer_unit_path is not None:
        timer_cadence = resolve_timer_cadence(
            timer_unit_path, expected_service_unit=expected_service_unit
        )
        if expected_cadence is not None and timer_cadence != expected_cadence:
            raise ApprovalError(
                f"Timer OnCalendar cadence {timer_cadence!r} disagrees with expected cadence {expected_cadence!r}"
            )
        if should_verify_systemd_timer(timer_unit_path, verify_systemd_timer):
            verify_loaded_systemd_timer(
                timer_unit_path,
                expected_cadence=expected_cadence or timer_cadence,
                expected_service_unit=expected_service_unit,
                runner=systemd_runner,
            )

    target = (RECURRING_APPROVAL if expected_cadence in RECURRING_CADENCES else APPROVAL) if approval_path is None else approval_path
    uid = EXPECTED_APPROVAL_UID if expected_uid is None else expected_uid
    try:
        raw = _read_regular_file_bytes(
            target,
            label="Stage 4B Owner approval",
            check_owner_uid=uid,
            forbid_group_world_write=True,
        )
    except FileNotFoundError as exc:
        raise ApprovalError(f"Stage 4B Owner approval is required: {target} is missing") from exc
    except (OSError, PermissionError, ValueError) as exc:
        raise ApprovalError(f"Stage 4B Owner approval invalid: {exc}") from exc

    try:
        data = _parse_strict_json(raw, "Stage 4B Owner approval")
    except ValueError as exc:
        raise ApprovalError(str(exc)) from exc

    recurring = expected_cadence in RECURRING_CADENCES
    keys = data.keys()
    required = REQUIRED_APPROVAL_KEYS | (RECURRING_KEYS | {"schema"} if recurring else set())
    missing = sorted(required - keys)
    unknown = sorted(keys - (required | OPTIONAL_APPROVAL_KEYS))
    if missing or unknown:
        raise ApprovalError(
            f"Stage 4B Owner approval schema mismatch: missing={missing}, unknown={unknown}"
        )

    cadence = data["cadence"]
    if isinstance(cadence, str) and cadence in RECURRING_CADENCES and not recurring:
        raise ApprovalError("Explicit V2 recurrence mode required")
    if not isinstance(cadence, str) or cadence not in ALLOWED_CADENCES:
        raise ApprovalError(f"Approval cadence must be one of {sorted(ALLOWED_CADENCES)}")
    if expected_cadence is not None and cadence != expected_cadence:
        raise ApprovalError(
            f"Approval cadence {cadence!r} does not match expected cadence {expected_cadence!r}"
        )
    if timer_cadence is not None and cadence != timer_cadence:
        raise ApprovalError(
            f"Approval cadence {cadence!r} does not match timer OnCalendar cadence {timer_cadence!r}"
        )

    destination = data["approved_destination"]
    if not isinstance(destination, str) or not DESTINATION_RE.fullmatch(destination):
        raise ApprovalError("Approval approved_destination must be a non-secret channel/chat identifier")
    lowered_dest = destination.lower()
    if lowered_dest.startswith(_SECRET_PREFIXES) or any(word in lowered_dest for word in _SECRET_SUBSTRINGS):
        raise ApprovalError("Approval approved_destination must never contain credentials or secret-like tokens")

    revoked = data["revoked"]
    if type(revoked) is not bool:
        raise ApprovalError("Approval field revoked must be a JSON boolean")
    if revoked is True:
        raise ApprovalError("Stage 4B Owner approval is revoked")

    valid_from = _parse_utc_iso8601(data["valid_from_utc"], "valid_from_utc")
    valid_until = _parse_utc_iso8601(data["valid_until_utc"], "valid_until_utc")
    if valid_from >= valid_until:
        raise ApprovalError("Approval valid_from_utc must be strictly earlier than valid_until_utc")

    if recurring and valid_until - valid_from > MAX_RECURRENCE:
        raise ApprovalError("V2 recurrence window exceeds 365 days")

    now_utc = (datetime.now(timezone.utc) if now is None else now).astimezone(timezone.utc)
    if now_utc < valid_from:
        raise ApprovalError(
            f"Stage 4B Owner approval is not yet active (valid_from_utc={valid_from.isoformat()})"
        )
    if now_utc >= valid_until:
        raise ApprovalError(
            f"Stage 4B Owner approval has expired (valid_until_utc={valid_until.isoformat()})"
        )

    schema = RECURRING_SCHEMA if recurring else APPROVAL_SCHEMA
    if "schema" in data and data["schema"] != schema:
        raise ApprovalError(f"Approval schema must equal {schema!r}")
    daily_limits = None
    if recurring:
        policy = load_sibling("cadence_policy")
        normal_minutes, active_minutes = RECURRING_CADENCES[cadence]
        policy_id = policy.POLICY if cadence == CADENCE_V2 else "S6_UTC_GRID_CONFIGURED_FULL_PLAN_V1"
        if data["policy"] != policy_id or any(
            type(data[key]) is not int or data[key] != expected
            for key, expected in (("normal_minutes", normal_minutes), ("active_minutes", active_minutes), ("summary_hours", 4))
        ):
            raise ApprovalError("V2 cadence policy identity mismatch")
        limits = data["daily_limits"]
        names = ("cycles", "requests", "weight")
        if type(limits) is not dict or set(limits) != set(names) or any(
            type(limits[key]) is not int or not 1 <= limits[key] <= cap
            for key, cap in zip(names, policy.DAILY_MAX, strict=True)
        ):
            raise ApprovalError("V2 daily limits invalid")
        daily_limits = tuple(limits[key] for key in names)
        for key in ("release_manifest_sha256", "feishu_config_sha256"):
            if not isinstance(data[key], str) or not SHA256_RE.fullmatch(data[key]):
                raise ApprovalError(f"Invalid {key}")
        try:
            release = _read_regular_file_bytes(
                release_manifest_path, label="Release manifest", check_owner_uid=uid,
                forbid_group_world_write=True, max_bytes=1_048_576,
            )
        except (OSError, ValueError) as exc:
            raise ApprovalError("V2 release manifest unavailable") from exc
        if not hmac.compare_digest(hashlib.sha256(release).hexdigest(), data["release_manifest_sha256"]):
            raise ApprovalError("V2 release manifest pin mismatch")
    if "approved_at_utc" in data:
        _parse_utc_iso8601(data["approved_at_utc"], "approved_at_utc")
    for text_field in ("approved_by", "note"):
        if text_field in data:
            val = data[text_field]
            if not isinstance(val, str) or not 0 < len(val.strip()) <= 256 or not val.isprintable():
                raise ApprovalError(f"Approval optional field {text_field} must be a short printable string")

    config_sha = data["config_sha256"]
    if not isinstance(config_sha, str) or not SHA256_RE.fullmatch(config_sha):
        raise ApprovalError("Approval config_sha256 must be a 64-character lowercase hex digest")

    try:
        actual_sha = compute_config_sha256(config_path, expected_uid=uid if config_path is not None else None)
    except (RuntimeError, ValueError) as exc:
        raise ApprovalError(f"Cannot verify personal config digest: {exc}") from exc

    if not hmac.compare_digest(config_sha, actual_sha):
        raise ApprovalError(
            f"Approval config_sha256 mismatch: expected {actual_sha}, got {config_sha}"
        )

    return ApprovalRecord(
        cadence=cadence,
        approved_destination=destination,
        config_sha256=config_sha,
        valid_from_utc=valid_from,
        valid_until_utc=valid_until,
        revoked=revoked, daily_limits=daily_limits,
        release_manifest_sha256=data.get("release_manifest_sha256"),
        feishu_config_sha256=data.get("feishu_config_sha256"),
    )


def invoke(command: str, *args: str) -> dict[str, object]:
    completed = subprocess.run([BIN / command, *args], check=True, stdout=subprocess.PIPE, text=True)
    result = json.loads(completed.stdout)
    if not isinstance(result, dict):
        raise TypeError(f"Unexpected {command} response")
    return result


def run(
    *,
    expected_cadence: str | None = None,
    timer_unit_path: Path | None = None,
    manual_field_run: bool = False,
    verify_systemd_timer: bool = False,
    systemd_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    approval_path: Path | None = None,
    config_path: Path | None = None,
    expected_uid: int | None = None,
) -> dict[str, object]:
    """Validate Owner authorization, execute one retry-free scan, and deliver its cards fail-closed."""
    if manual_field_run and (timer_unit_path is not None or verify_systemd_timer is True):
        raise ApprovalError("--manual-field-run cannot be combined with --timer-unit or --verify-systemd-timer")
    if verify_systemd_timer is True and timer_unit_path is None:
        raise ApprovalError("--verify-systemd-timer requires --timer-unit")
    if not manual_field_run and timer_unit_path is None:
        raise ApprovalError(
            "Explicit execution mode is required (DIRECT_API_NO_MODE): "
            "pass manual_field_run=True or timer_unit_path with verify_systemd_timer=True"
        )
    if timer_unit_path is not None and verify_systemd_timer is not True:
        raise ApprovalError(
            "Live timer execution requires verify_systemd_timer=True (OFFLINE_TIMER_LIVE_PATH): "
            "offline timer-file validation is preflight-only"
        )
    if expected_cadence in RECURRING_CADENCES:
        raise ApprovalError("Use V2 recurrence entrypoint with a verified loaded timer")
    if expected_cadence is None:
        raise ApprovalError("Runtime cadence binding (--expected-cadence) is required")

    effective_verify_timer = timer_unit_path is not None

    def _current_now() -> datetime:
        if clock is not None:
            return clock()
        return datetime.now(timezone.utc) if now is None else now

    check_environment()
    initial_approval = validate_approval(
        approval_path=approval_path,
        config_path=config_path,
        now=_current_now(),
        expected_uid=expected_uid,
        expected_cadence=expected_cadence,
        timer_unit_path=timer_unit_path,
        verify_systemd_timer=effective_verify_timer,
        systemd_runner=systemd_runner,
    )

    scan = invoke("quant", "scan", "--live", "--stage", STAGE, "--yes")
    card_ids = scan.get("card_ids")
    if (
        scan.get("stage") != STAGE
        or scan.get("lane") != "PERSONAL_PUBLIC_MARKET_GENUINE"
        or scan.get("market_status") != "EVALUATED"
        or scan.get("retry") != 0
        or scan.get("cards") != 3
        or not isinstance(card_ids, list)
        or len(card_ids) != 3
        or any(not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id) for card_id in card_ids)
        or len(set(card_ids)) != 3
    ):
        raise ValueError("Expected three distinct genuine card IDs from a retry-free scan")

    delivered: list[str] = []
    for idx, card_id in enumerate(card_ids):
        unattempted = tuple(card_ids[idx + 1 :])
        try:
            check_environment()
            current_approval = validate_approval(
                approval_path=approval_path,
                config_path=config_path,
                now=_current_now(),
                expected_uid=expected_uid,
                expected_cadence=expected_cadence,
                timer_unit_path=timer_unit_path,
                verify_systemd_timer=effective_verify_timer,
                systemd_runner=systemd_runner,
            )
            if (
                current_approval.cadence != initial_approval.cadence
                or current_approval.approved_destination != initial_approval.approved_destination
                or current_approval.config_sha256 != initial_approval.config_sha256
            ):
                raise ApprovalError("Stage 4B Owner approval binding changed between scan and delivery")
        except (ApprovalError, RuntimeError) as exc:
            raise PartialDeliveryError(
                failed_card_id=card_id,
                delivered_card_ids=tuple(delivered),
                unattempted_card_ids=unattempted,
                reason=f"inter-stage re-validation failed: {exc}",
            ) from exc

        try:
            delivery = invoke(
                "quant-bridge",
                "send",
                "--state",
                STATE,
                "--card-id",
                card_id,
                "--live-feishu",
                "--expected-receive-id",
                current_approval.approved_destination,
            )
        except (OSError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
            stderr = getattr(exc, "stderr", None)
            detail = f"{type(exc).__name__}: {exc}"
            if isinstance(stderr, str) and stderr.strip():
                detail = f"{detail}; stderr={stderr.strip()}"
            raise PartialDeliveryError(
                failed_card_id=card_id,
                delivered_card_ids=tuple(delivered),
                unattempted_card_ids=unattempted,
                reason=detail,
            ) from exc

        status = delivery.get("status")
        if delivery.get("card_id") != card_id or status not in ("SENT", "ALREADY_SENT"):
            raise PartialDeliveryError(
                failed_card_id=card_id,
                delivered_card_ids=tuple(delivered),
                unattempted_card_ids=unattempted,
                reason=f"status={status!r}, response_card_id={delivery.get('card_id')!r}",
            )

        delivered.append(card_id)
        print(f"Market Structure Radar {card_id} {status}", flush=True)

    return {
        "cadence": initial_approval.cadence,
        "approved_destination": initial_approval.approved_destination,
        "config_sha256": initial_approval.config_sha256,
        "delivered": delivered,
    }


def verify_runtime_release(manifest_path, manifest_pin):
    """Check the installed wheel payload and the four scheduler scripts against the approved manifest."""
    uid = EXPECTED_APPROVAL_UID
    raw = _read_regular_file_bytes(
        manifest_path, label="Release manifest", check_owner_uid=uid,
        forbid_group_world_write=True, max_bytes=1_048_576,
    )
    if hashlib.sha256(raw).hexdigest() != manifest_pin:
        raise ApprovalError("V2 release manifest changed")
    manifest = _parse_strict_json(raw, "Release manifest")
    if manifest.get("schema") != "QUANT_S5_UNIFIED_RELEASE_V1":
        raise ApprovalError("V2 release manifest schema")
    site = Path(sysconfig.get_path("purelib")).resolve()
    script_dir = Path(__file__).resolve().parent
    scripts = ("run_radar.py", "cadence_policy.py", "preflight_radar.py", "run_analysis.py")
    profile = manifest.get("release_profile")
    if profile in ("G2_NATIVE_DAILY_USE", "G25_DAILY_USE_UX", "V13_MULTI_HORIZON_ADVISORY"):
        scripts += ("run_guardian.py", "run_feishu_ingress.py")
    if profile in ("G25_DAILY_USE_UX", "V13_MULTI_HORIZON_ADVISORY"):
        scripts += ("bootstrap_daily_use.py",)
    if profile == "V13_MULTI_HORIZON_ADVISORY":
        scripts += ("horizon_advisory.py",)
    pins = manifest["python_payloads"]
    if not all(any(key.startswith(name + "/") for key in pins)
               for name in ("quant_core", "quant_agent_bridge", "quant_research", "quant_transport")):
        raise ApprovalError("V2 release package pins missing")
    pinned = [(script_dir, name, manifest["managed_assets"]["infrastructure/s6-radar/" + name])
              for name in scripts]
    pinned.extend((site, relative, pin) for relative, pin in pins.items())
    for root, relative, expected in pinned:
        target = root / relative
        if target == root or not target.is_relative_to(root) or ".." in target.parts or target.resolve() != target:
            raise ApprovalError("V2 release asset path invalid")
        data = _read_regular_file_bytes(target, label="Release asset", check_owner_uid=uid,
                                        forbid_group_world_write=True, max_bytes=1_048_576)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ApprovalError("V2 release asset bytes drifted")


@dataclass(frozen=True)
class FieldApproval:
    approval_id: str
    tick_ms: int
    approved_destination: str
    config_sha256: str
    feishu_config_sha256: str
    release_manifest_sha256: str
    max_weight: int
    demonstrate_no_setup: bool
    enqueue_analysis: bool
    document_sha256: str
    daily_limits = None


FIELD_UNITS = ("quant-s6-radar.service", "quant-s6-radar.timer",
               "quant-s5-analysis.service", "quant-s5-analysis.timer")


def validate_field_approval(path, *, state_dir, release_path, now, runner, expected_uid):
    raw = _read_regular_file_bytes(path, label="V2 Field approval", check_owner_uid=expected_uid,
                                  forbid_group_world_write=True, require_owner_only_mode=True)
    approved = _parse_strict_json(raw, "V2 Field approval")
    required = {"schema", "approval_id", "tick_utc", "valid_from_utc", "valid_until_utc", "approved_destination",
                "config_sha256", "feishu_config_sha256", "release_manifest_sha256", "max_gets", "max_weight",
                "retry", "demonstrate_no_setup", "enqueue_analysis", "unit_states", "revoked"}
    if set(approved) != required or approved["schema"] != "QUANT_S5_V2_FIELD_ONE_SHOT_V1":
        raise ApprovalError("FIELD_APPROVAL_SCHEMA")
    for name in ("approval_id", "config_sha256", "feishu_config_sha256", "release_manifest_sha256"):
        if not isinstance(approved[name], str) or not SHA256_RE.fullmatch(approved[name]):
            raise ApprovalError("FIELD_APPROVAL_PIN")
    destination = approved["approved_destination"]
    if (not isinstance(destination, str) or not DESTINATION_RE.fullmatch(destination)
            or destination.lower().startswith(_SECRET_PREFIXES)
            or any(word in destination.lower() for word in _SECRET_SUBSTRINGS)):
        raise ApprovalError("FIELD_DESTINATION_INVALID")
    if (approved["revoked"] is not False or any(type(approved[key]) is not bool
            for key in ("demonstrate_no_setup", "enqueue_analysis"))):
        raise ApprovalError("FIELD_APPROVAL_REVOKED_OR_INVALID")
    if (type(approved["max_gets"]) is not int or approved["max_gets"] != 39
            or type(approved["retry"]) is not int or approved["retry"] != 0
            or type(approved["max_weight"]) is not int or not 1 <= approved["max_weight"] <= 240):
        raise ApprovalError("FIELD_APPROVAL_BUDGET")
    start = _parse_utc_iso8601(approved["valid_from_utc"], "Field valid_from_utc")
    expiry = _parse_utc_iso8601(approved["valid_until_utc"], "Field valid_until_utc")
    tick_time = _parse_utc_iso8601(approved["tick_utc"], "Field tick_utc")
    tick = int(tick_time.timestamp() * 1000)
    if (tick <= 0 or tick % 900_000 or not start <= now < expiry
            or not timedelta(0) < expiry - start <= timedelta(minutes=10)
            or not start <= tick_time + timedelta(seconds=15) < expiry):
        raise ApprovalError("FIELD_APPROVAL_TIME_INVALID")
    units = approved["unit_states"]
    if type(units) is not dict or set(units) != set(FIELD_UNITS) or any(
        value not in ("ABSENT", "DISABLED") for value in units.values()
    ):
        raise ApprovalError("FIELD_SYSTEMD_APPROVAL_INVALID")
    try:
        load_sibling("preflight_radar").verify_field_units(units, runner)
    except ValueError as exc:
        raise ApprovalError(str(exc)) from exc
    from quant_core.radar_runtime import radar_feishu_config

    pins = {"config_sha256": state_dir / "config.json", "feishu_config_sha256": radar_feishu_config(state_dir),
            "release_manifest_sha256": release_path}
    for name, target in pins.items():
        contents = _read_regular_file_bytes(target, label=name, check_owner_uid=expected_uid,
                                           forbid_group_world_write=True, max_bytes=1_048_576,
                                           require_owner_only_mode=name != "release_manifest_sha256")
        if not hmac.compare_digest(hashlib.sha256(contents).hexdigest(), approved[name]):
            raise ApprovalError("FIELD_APPROVAL_PIN_DRIFT")
    from quant_agent_bridge.feishu_sender import FeishuConfig

    recipient = FeishuConfig.load(radar_feishu_config(state_dir), expected_sha256=approved["feishu_config_sha256"])
    if recipient.receive_id != destination:
        raise ApprovalError("FIELD_DESTINATION_BINDING_CHANGED")
    return FieldApproval(
        approved["approval_id"], tick, destination, approved["config_sha256"], approved["feishu_config_sha256"],
        approved["release_manifest_sha256"], approved["max_weight"], approved["demonstrate_no_setup"],
        approved["enqueue_analysis"], hashlib.sha256(raw).hexdigest(),
    )


def _outbox_status(state_dir, destination, card_id, card_digest):
    """Read an exact receipt without creating or altering the existing Outbox."""
    path = state_dir / "bridge_outbox.sqlite"
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            return None
        preflight = load_sibling("preflight_radar")
        with preflight._readonly_sqlite(path, preflight.OUTBOX_APP_ID, "Bridge Outbox") as db:
            row = db.execute(
                "SELECT state FROM delivery_events WHERE card_id=? AND receive_id=? AND card_digest=? "
                "ORDER BY seq DESC LIMIT 1", (card_id, destination, card_digest),
            ).fetchone()
        if row is not None:
            return {"PROVIDER_ACK": "SENT", "FAILED": "FAILED", "ATTEMPTED": "UNKNOWN_DELIVERY",
                    "UNKNOWN_DELIVERY": "UNKNOWN_DELIVERY"}.get(row["state"])
    except (OSError, ValueError, sqlite3.Error):
        return None
    return None


def _reconcile_alerts(ledger, state_dir, destination):
    reconciled = []
    for attempt, card_id, card_digest in ledger.uncertain_alerts(destination):
        state = _outbox_status(state_dir, destination, card_id, card_digest) or "UNKNOWN_DELIVERY"
        ledger.finish_alert(attempt, state)
        reconciled.append({"card_id": card_id, "state": state})
    return reconciled


@dataclass(frozen=True)
class S9BridgeBinding:
    """Explicit opt-in local binding paths passed across the Radar -> quant-bridge boundary.

    Passes ONLY canonical local file paths and cycle_id; never serializes caller approval
    documents or publishability envelopes across the subprocess boundary.
    """

    cycle_id: str
    shadow_root: Path
    selection_path: Path
    approval_path: Path
    config_path: Path
    release_manifest_path: Path
    feishu_config_path: Path

    def cli_args(self) -> tuple[str, ...]:
        if not isinstance(self.cycle_id, str) or not CARD_ID.fullmatch(self.cycle_id):
            raise ApprovalError("S9_INVALID_CYCLE_ID")
        paths = (
            ("--s9-shadow-root", self.shadow_root),
            ("--s9-selection-path", self.selection_path),
            ("--s9-approval-path", self.approval_path),
            ("--s9-config-path", self.config_path),
            ("--s9-release-manifest-path", self.release_manifest_path),
            ("--s9-feishu-config-path", self.feishu_config_path),
        )
        args: list[str] = ["--s9-cycle-id", self.cycle_id]
        for flag, target in paths:
            if not isinstance(target, Path) or not target.is_absolute() or ".." in target.parts:
                raise ApprovalError(f"S9_UNTRUSTED_PATH:{flag}")
            args.extend((flag, target.as_posix()))
        return tuple(args)


def deliver_s9_cycle_cards(
    *,
    state_dir: Path,
    card_ids: Sequence[str],
    s9_binding: S9BridgeBinding,
    expected_receive_id: str | None = None,
    expected_feishu_config_sha256: str | None = None,
    radar_v2: bool = False,
    live_feishu: bool = True,
    call=None,
) -> list[dict[str, object]]:
    """Deliver S9 cycle cards across the real quant-bridge subprocess boundary, fail-closed."""
    check_environment()
    if not isinstance(s9_binding, S9BridgeBinding):
        raise ApprovalError("S9_GATE_BINDING_INCOMPLETE")
    binding_args = s9_binding.cli_args()
    caller = invoke if call is None else call
    normalized_ids = list(card_ids)
    if any(not isinstance(cid, str) or not CARD_ID.fullmatch(cid) for cid in normalized_ids):
        raise ValueError("Invalid card_id in S9 delivery batch")
    delivered: list[str] = []
    outcomes: list[dict[str, object]] = []
    for idx, card_id in enumerate(normalized_ids):
        unattempted = tuple(normalized_ids[idx + 1 :])
        cmd: list[str] = [
            "quant-bridge",
            "send",
            "--state",
            str(state_dir),
            "--card-id",
            card_id,
            "--live-feishu" if live_feishu else "--dry-run",
        ]
        if radar_v2:
            cmd.append("--radar-v2")
        if live_feishu:
            cmd.extend(["--config", s9_binding.feishu_config_path.as_posix()])
            if expected_receive_id is not None:
                cmd.extend(["--expected-receive-id", expected_receive_id])
            if expected_feishu_config_sha256 is not None:
                cmd.extend(["--expected-feishu-config-sha256", expected_feishu_config_sha256])
        cmd.extend(binding_args)
        try:
            outcome = caller(*cmd)
        except (OSError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
            stderr = getattr(exc, "stderr", None)
            detail = f"{type(exc).__name__}: {exc}"
            if isinstance(stderr, str) and stderr.strip():
                detail = f"{detail}; stderr={stderr.strip()}"
            raise PartialDeliveryError(
                failed_card_id=card_id,
                delivered_card_ids=tuple(delivered),
                unattempted_card_ids=unattempted,
                reason=detail,
            ) from exc
        status = outcome.get("status")
        valid_statuses = ("SENT", "ALREADY_SENT") if live_feishu else ("DRY_RUN",)
        if outcome.get("card_id") != card_id or status not in valid_statuses:
            raise PartialDeliveryError(
                failed_card_id=card_id,
                delivered_card_ids=tuple(delivered),
                unattempted_card_ids=unattempted,
                reason=f"status={status!r}, response_card_id={outcome.get('card_id')!r}",
            )
        delivered.append(card_id)
        outcomes.append(outcome)
    return outcomes


def _deliver_alerts(ledger, state_dir, selection, initial, approve, call, *,
                    s9_binding: S9BridgeBinding | None = None, fallback_cards=()):
    from quant_core.model import digest

    deliveries = []
    stopped = False
    destination = initial.approved_destination
    s9_args = s9_binding.cli_args() if s9_binding is not None else ()
    for card, events in selection:
        card_id = card["card_id"]
        entry = {"card_id": card_id, "events": [event["code"] for event in events],
                 "state": "NOT_ATTEMPTED", "render": None}
        deliveries.append(entry)
        if stopped:
            continue
        try:
            if approve() != initial:
                raise ApprovalError("V2 delivery binding changed")
        except (OSError, ValueError, RuntimeError):
            entry["state"], stopped = "APPROVAL_CHANGED", True
            continue
        card_digest = digest(card)
        attempt, reserved = ledger.reserve_alert(destination, card_id, card_digest, events)
        if attempt is None:
            entry["state"] = "SUPPRESSED_DUPLICATE_EFFECT"
            continue
        entry["events"] = [event["code"] for event in reserved]
        state, render = None, None
        try:
            cmd = [
                "quant-bridge", "send", "--state", str(state_dir), "--card-id", card_id,
                "--live-feishu", "--radar-v2", "--expected-receive-id", destination,
                "--expected-feishu-config-sha256", initial.feishu_config_sha256,
            ]
            if card_id in fallback_cards:
                cmd.append("--deterministic-fallback")
            if s9_binding is not None:
                cmd.extend(["--config", s9_binding.feishu_config_path.as_posix(), *s9_args])
            outcome = call(*cmd)
            render = (outcome.get("radar_v2") or {}).get("render")
            if outcome.get("card_id") == card_id and render in {"V2", "V2_DEGRADED"}:
                state = outcome.get("status")
        except (OSError, TypeError, ValueError, subprocess.CalledProcessError):
            pass
        if state not in {"SENT", "ALREADY_SENT", "FAILED"}:
            state = _outbox_status(state_dir, destination, card_id, card_digest) or "UNKNOWN_DELIVERY"
        ledger.finish_alert(attempt, state, render)
        entry.update(state=state, render=render)
        stopped = state not in {"SENT", "ALREADY_SENT"}
    return deliveries


def run_field(*, wave2_offline=None, **kwargs):
    """Run one separately approved field scan or an explicitly supplied offline cycle."""
    if wave2_offline is not None:
        if kwargs:
            raise ValueError("WAVE_II_OFFLINE_AND_FIELD_OPTIONS_CONFLICT")
        return run_wave2_offline(**wave2_offline)
    return _run_v2(field=True, **kwargs)


def run_recurrence(*, timer_unit_path: Path, **kwargs):
    return _run_v2(timer_unit_path=timer_unit_path, **kwargs)


def _s9_radar_approval(activation, initial, release_path, now):
    from quant_agent_bridge.feishu_sender import FeishuConfig

    bundle = activation.validate_approval(now)
    approval = bundle.approval
    if (activation.release_manifest_path != release_path or approval is None
            or approval.config_sha256 != initial.config_sha256
            or approval.release_manifest_sha256 != initial.release_manifest_sha256
            or approval.feishu_config_sha256 != initial.feishu_config_sha256
            or approval.approved_destination != initial.approved_destination):
        raise ApprovalError("S9_RADAR_APPROVAL_MISMATCH")
    from quant_core.radar_runtime import radar_feishu_config

    target = FeishuConfig.load(radar_feishu_config(activation.state), expected_sha256=approval.feishu_config_sha256)
    if target.receive_id != approval.approved_destination:
        raise ApprovalError("S9_RADAR_DESTINATION_MISMATCH")
    return bundle


def _s9_runtime(activation, source, *, revalidate, recovery_symbols=None):
    from quant_core.collector import ORIGIN_GENUINE
    from quant_core.strategy_runtime import CausalAdapterInputProvider, StrategyRuntime
    from quant_core.strategy_selection import SelectionManager

    class InputProvider(CausalAdapterInputProvider):
        def acquire(self, *, cycle_ms, symbols):
            revalidate()
            generation = super().acquire(cycle_ms=cycle_ms, symbols=recovery_symbols or symbols)
            if (generation.source_publication_sha256 != source["publication_sha256"]
                    or generation.bar_cutoff_ms != source["bar_cutoff_ms"]
                    or generation.cycle_ms != source["as_of_ms"]):
                raise ApprovalError("S9_RUNTIME_SOURCE_MISMATCH")
            return generation

    return StrategyRuntime(
        selection_manager=SelectionManager(**activation.approval_paths(), require_owner_only_mode=True),
        input_provider=InputProvider(
            evidence_db=activation.state / "market_evidence.sqlite", lineage_origin=ORIGIN_GENUINE,
            scan_resolver=lambda _: source["scan"],
        ),
        shadow_root=activation.shadow_root, legacy_state_dir=activation.state,
    )


def _recover_s9(activation, reader, pending, *, revalidate, now, normal_minutes=15):
    from quant_core.cli import s9_market_publication
    from quant_core.collector import completed_end

    cycle_id = pending["cycle_id"]
    boundary = pending["boundary_identity"]
    started = next((event for event in reader.events(cycle_id=cycle_id) if event["status"] == "CYCLE_STARTED"), {})
    baseline = (started.get("reconciliation_detail") or {}).get("legacy_recovery_baseline") or {}
    scan_ids = {row["expected_source_scan_id"] for row in baseline.get("per_step", {}).values()}
    if len(scan_ids) != 1:
        raise ApprovalError("S9_RECOVERY_SOURCE_AMBIGUOUS")
    scan = next(iter(scan_ids))
    source = s9_market_publication(activation.state, scan)
    if (source["publication_sha256"] != boundary["source_publication_sha256"]
            or source["as_of_ms"] != boundary["cycle_ms"]
            or source["bar_cutoff_ms"] != boundary["bar_cutoff_ms"]):
        raise ApprovalError("S9_RECOVERY_SOURCE_MISMATCH")
    approved = revalidate()
    if (approved.selection.canonical_sha256 != boundary["selection_canonical_sha256"]
            or approved.approval.raw_sha256 != boundary["approval_raw_sha256"]):
        raise ApprovalError("S9_RECOVERY_APPROVAL_MISMATCH")
    slots = (boundary["eligible_identity"], *boundary["drain_identities"], *boundary["shadow_identities"])
    symbols = (
        tuple(sorted({step[3] for step in boundary["planned_steps"]}))
        if completed_end("5m", boundary["bar_cutoff_ms"]) % (normal_minutes * 60_000)
        else tuple(sorted({symbol for slot in slots for symbol in slot["symbols"]}))
    )
    if "symbols" in source or "symbol_errors" in source:
        from quant_core.admission import CausalAdapter

        qualified = CausalAdapter(activation.state / "market_evidence.sqlite").qualified_symbols(scan)
        symbols = tuple(symbol for symbol in symbols if symbol in qualified)
    runtime = _s9_runtime(activation, source, revalidate=revalidate, recovery_symbols=symbols)
    # STARTED/STEP_COMMITTED may be followed by a durable unreceipted commit.
    # The accepted runtime proves that case using the hashed pre-cycle baseline.
    recovery_id = (pending["recovery_identity_id"] if pending["status"] not in
                   {"CYCLE_STARTED", "STEP_COMMITTED"} else None)
    return runtime.reconcile_cycle(
        cycle_id, expected_recovery_identity_id=recovery_id,
        expected_selection_digest=boundary["selection_canonical_sha256"],
        expected_approval_digest=boundary["approval_raw_sha256"], now_utc=now(),
    )


def _produce_s9(activation, *, tick, symbols, initial, revalidate, now):
    from quant_agent_bridge.cli import product_s9_gate
    from quant_core.cli import collect_s9_radar, s9_market_publication
    from quant_core.collector import ORIGIN_GENUINE
    from quant_core.radar_runtime import assemble_contexts
    from quant_core.reader import CoreJournalReader

    collected = collect_s9_radar(activation, tick=tick, config_pin=initial.config_sha256, revalidate=revalidate)
    source = s9_market_publication(activation.state, collected["scan"])
    if any(source[key] != collected[key] for key in (
        "scan", "run_id", "as_of_ms", "bar_cutoff_ms", "attempts", "total_weight", "retry",
    )):
        raise ApprovalError("S9_COLLECTED_PUBLICATION_MISMATCH")
    revalidate()
    runtime = _s9_runtime(activation, source, revalidate=revalidate)
    if "symbols" in collected or "symbol_errors" in collected:
        qualified = tuple(collected["fast_age_ms"])
        symbols = tuple(symbol for symbol in qualified if symbols is None or symbol in symbols)
    cycle = runtime.run_cycle(source["as_of_ms"], now_utc=now(), symbols=symbols)
    revalidate()
    gate = product_s9_gate(activation)
    intent = gate.prepare_publication_intent(cycle.cycle_id, now_utc=now())
    if (cycle.publication_suppressed or not cycle.final_publication_approved
            or cycle.cycle_boundary_identity["source_publication_sha256"] != source["publication_sha256"]
            or cycle.bar_cutoff_ms != source["bar_cutoff_ms"] or cycle.cycle_ms != source["as_of_ms"]
            or cycle.cycle_receipt_id != intent.cycle_receipt_id
            or cycle.logical_publication_id != intent.logical_publication_id
            or cycle.recovery_identity_id != intent.recovery_identity_id
            or cycle.production_card_ids != intent.production_card_ids):
        raise ApprovalError("S9_TERMINAL_RECEIPT_MISMATCH")
    reader = CoreJournalReader(activation.state / "decision.sqlite")
    cards = [reader.card(cid) for cid in intent.production_card_ids]
    for card in cards:
        receipt = (card or {}).get("evaluation_receipt") or {}
        if (receipt.get("source_scan_id") != source["scan"]
                or receipt.get("source_publication_sha256") != source["publication_sha256"]):
            raise ApprovalError("S9_CARD_SOURCE_MISMATCH")
        gate.recheck_publication_intent(intent, expected_card_id=card["card_id"], card=card, now_utc=now())
    binding = S9BridgeBinding(cycle_id=cycle.cycle_id, shadow_root=activation.shadow_root,
                              **activation.approval_paths())
    scan = collected | {
        "card_ids": list(intent.production_card_ids),
        "s9_cycle_receipt_id": intent.cycle_receipt_id,
        "radar_v2": {"scan": "PUBLISHED",
                     "cards": assemble_contexts(activation.state, source, cards, origin=ORIGIN_GENUINE)},
    }
    return scan, binding


def _run_event_advisory(bus, policy, root, reader, allowed_cards, universe, *,
                        authorized, clock_ms, account_provider=None, events=(), tick=None,
                        horizon_cards=None, horizon_contexts=None):
    from quant_agent_bridge.context_reader import read_card_context
    from quant_agent_bridge.event_advisory import FixtureAdvisoryBackend, FixtureAdvisoryV2Backend
    from quant_agent_bridge.event_llm_gate import EventAdvisoryGate
    from quant_agent_bridge.hermes_runs_client import hermes_loopback_advisory_backend
    from quant_core.collector import GENUINE
    from quant_core.opportunity_triage import TriageCandidate, triage_opportunities

    horizon_cards = horizon_cards or {}
    horizon_contexts = horizon_contexts or {}

    def load_card(event):
        if event.source_card_id in horizon_contexts:
            return horizon_cards[event.source_card_id]
        if event.source_lane != GENUINE or event.source_card_id not in allowed_cards or event.symbol not in universe:
            raise ValueError("EVENT_CARD_OUTSIDE_APPROVAL")
        card = reader.card(event.source_card_id)
        if card is None:
            raise ValueError("EVENT_CARD_MISSING")
        return card, read_card_context(root, card, card_lane="GENUINE", symbols=universe)

    assessments = {}
    if policy.advisory_version == "v1":
        backend = FixtureAdvisoryBackend()
    else:
        backend = (hermes_loopback_advisory_backend(os.environ.get("CREDENTIALS_DIRECTORY"), policy.native_provider)
                   if policy.native_provider is not None else FixtureAdvisoryV2Backend())
        candidates = {}
        for event in events:
            if (event.market_status in ("WATCH", "EXECUTABLE")
                    and event.source_card_id not in candidates and event.source_card_id not in horizon_contexts):
                card, context = load_card(event)
                candidates[event.source_card_id] = TriageCandidate(card, context)
        if candidates:
            assessments = {item.source_card_id: item for item in triage_opportunities(
                tuple(candidates.values()), tick_ms=tick, now_ms=clock_ms(),
            )}
    gate = EventAdvisoryGate(bus, policy, backend, account_provider=account_provider)
    results = []
    for _ in range(policy.max_events_per_cycle):
        if policy.advisory_version == "v2":
            outcome = gate.run_one_v2(
                clock_ms=clock_ms, load_card=load_card, authorized=authorized,
                load_context=lambda event, *_: horizon_contexts.get(
                    event.source_card_id, {"assessment": assessments.get(event.source_card_id)},
                ),
            )
        else:
            outcome = gate.run_one(clock_ms=clock_ms, load_card=load_card, authorized=authorized)
        if outcome is None:
            break
        results.append(outcome)
    return results


_V4_POLICY_SKIP_FALLBACK_REASONS = frozenset({
    "SYMBOL_COOLDOWN",
    "DAILY_CAP",
})
_V4_POLICY_SKIP_RECEIPT_REASONS = frozenset({
    "ASSESSMENT_UNVERIFIED",
    "ROUTED_ZERO_NO_LLM",
    "ADVISORY_ELIGIBILITY_VETOED",
    "ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY",
    "EVENT_SEVERITY_OR_CLOCK",
    "SYMBOL_COOLDOWN",
    "DAILY_CAP",
})
_V4_POLICY_SKIP_BUS_STATUSES = frozenset({
    "COOLDOWN",
    "DUPLICATE",
})


def _resolve_v4_advisory_state(
    *,
    card,
    ctx,
    receipt,
    raw_event,
    by_event_id,
    advisory_policy,
    event_policy_enabled,
    candidate_events,
    advisory_error,
    candidate_events_error,
):
    from quant_agent_bridge.event_advisory import validate_event_advisory_v2

    if (isinstance(receipt, dict) and receipt.get("card_a_delivery_ready")
            and isinstance(receipt.get("advisory"), dict)):
        raw_adv = receipt["advisory"]
        reason = receipt.get("reason")
        matched_event = by_event_id.get(raw_adv.get("event_id"))
        if (raw_adv.get("verification_status") != "VERIFIED"
                and reason in _V4_POLICY_SKIP_FALLBACK_REASONS):
            if matched_event is not None and isinstance(ctx, dict) and ctx.get("context") is None:
                matched_event = None
            return None, matched_event, "DETERMINISTIC_CORE_ONLY", reason
        advisory_obj = validate_event_advisory_v2(raw_adv)
        delivery_label = receipt.get("delivery_label")
        advisory_note = reason if raw_adv.get("verification_status") != "VERIFIED" else None
        return advisory_obj, matched_event, delivery_label, advisory_note

    matched_event = raw_event
    if matched_event is not None and isinstance(ctx, dict) and ctx.get("context") is None:
        matched_event = None
    if not advisory_policy.enabled:
        return None, matched_event, "AI_DISABLED", None
    if advisory_policy.native_provider is None or advisory_error or candidate_events_error:
        note = receipt.get("reason") if isinstance(receipt, dict) else (advisory_error or candidate_events_error)
        return None, matched_event, "AI_UNAVAILABLE", note
    if isinstance(receipt, dict):
        reason = receipt.get("reason")
        if reason in _V4_POLICY_SKIP_RECEIPT_REASONS:
            return None, matched_event, "DETERMINISTIC_CORE_ONLY", reason
        return None, matched_event, "AI_UNAVAILABLE", reason
    bus_status = (
        candidate_events.get(raw_event.event_id)
        if raw_event is not None and isinstance(candidate_events, dict)
        else None
    )
    if bus_status in _V4_POLICY_SKIP_BUS_STATUSES:
        return None, matched_event, "DETERMINISTIC_CORE_ONLY", bus_status
    if bus_status is not None:
        return None, matched_event, "AI_UNAVAILABLE", bus_status
    if event_policy_enabled and card.get("market_status") not in ("WATCH", "EXECUTABLE"):
        return None, matched_event, "DETERMINISTIC_CORE_ONLY", "POLICY_SKIPPED"
    return None, matched_event, "AI_UNAVAILABLE", None


def _radar_feishu_sender(
    state_dir: Path,
    *,
    expected_config_sha256: str,
    approved_destination: str,
    expected_uid: int | None = None,
    credentials_directory: str | Path | None = None,
):
    """Build FeishuSender with explicit default-off CLIENT05 callback credentials when pinned in config.json."""
    from quant_agent_bridge.facade import AgentFacade
    from quant_agent_bridge.feishu_sender import FeishuSender, resolve_client05_sender_credentials

    uid = os.geteuid() if expected_uid is None else expected_uid
    audience = signing_key = None
    v6_terminal = False
    config_path = state_dir / "config.json"
    if config_path.exists():
        raw = _read_regular_file_bytes(
            config_path,
            label="Personal config",
            check_owner_uid=uid,
            forbid_group_world_write=True,
            require_owner_only_mode=True,
        )
        if hashlib.sha256(raw).hexdigest() != expected_config_sha256:
            raise ApprovalError("Personal config digest drift before sender construction")
        data = _parse_strict_json(raw, "Personal config")
        callback_cfg = data.get("client05_callback")
        if callback_cfg is not None:
            creds_dir = credentials_directory if credentials_directory is not None else os.environ.get("CREDENTIALS_DIRECTORY")
            audience, signing_key = resolve_client05_sender_credentials(
                callback_cfg,
                approved_destination=approved_destination,
                credentials_directory=creds_dir,
            )
            v6_terminal = callback_cfg.get("enable_v6_terminal", False)
    return FeishuSender(
        AgentFacade(state_dir),
        client05=v6_terminal, client05_v6_terminal=v6_terminal,
        client05_audience=audience,
        client05_signing_key=signing_key,
    )


def _deliver_native_advisories(advisories, events, state, initial, approve, card_a_delivery, *, max_age_seconds, clock_ms):
    from quant_agent_bridge.event_advisory import validate_event_advisory_v2
    from quant_agent_bridge.facade import AgentFacade
    from quant_agent_bridge.feishu_sender import FeishuSender
    from quant_core.monitoring_contracts import utc_milliseconds

    acknowledged = {row["card_id"] for row in card_a_delivery if row["state"] in ("SENT", "ALREADY_SENT")}
    by_id = {event.event_id: event for event in events}
    sender = FeishuSender(AgentFacade(state))
    results = []
    for advisory in advisories:
        event = by_id.get(advisory["event_id"])
        if (advisory["verification_status"] != "VERIFIED" or event is None
                or event.source_card_id not in acknowledged):
            continue
        try:
            outcome = sender.send_event_advisory(
                event, validate_event_advisory_v2(advisory), expected_receive_id=initial.approved_destination,
                expected_config_sha256=initial.feishu_config_sha256, authorized=lambda: approve() == initial,
                clock_ms=clock_ms, deadline_ms=utc_milliseconds(event.tick_utc) + max_age_seconds * 1000,
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            outcome = {"advisory_id": advisory["advisory_id"], "status": "NOT_SENT", "delivery_status": "NOT_SENT"}
        results.append(outcome)
        if outcome["delivery_status"] != "SENT":
            break
    return results


def run_wave2_offline(
    *,
    enabled=False,
    root=None,
    candidates=(),
    tick_ms=None,
    clock=None,
    layer2_policy=None,
    instrument_terms=None,
    advisory_policy=None,
    backend=None,
    provider_authorized=False,
    delivery_authorized=False,
    retain_watchlist=False,
    shadow_inputs=(),
):
    """Run one opt-in Wave II cycle using synthetic cards and a loopback Layer 2 policy."""
    if enabled is not True:
        return {"status": "WAVE_II_DEFAULT_OFF"}
    from quant_agent_bridge.account_context_provider import ReadOnlyAccountContextProvider
    from quant_agent_bridge.candidate_events import classify_candidate_events
    from quant_agent_bridge.event_advisory import FixtureAdvisoryV2Backend
    from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
    from quant_core.account_context import fetch_open_orders
    from quant_core.collector import ORIGIN_FIXTURE, QA
    from quant_core.event_bus import EventBus, EventBusPolicy
    from quant_core.monitoring_contracts import LockedAccountContextProvider
    from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
    from quant_core.portfolio_risk import OwnerRiskPolicy, size_position_fixed_r
    from quant_core.position_guardian import PositionGuardian
    from quant_core.prospective_scorecard import ProspectiveScorecard
    from quant_core.regime_router import RegimeRouter
    from quant_core.strategy_contracts import FRAME_WIDTH_MS, StrategyEvaluationInput
    from quant_transport.layer2 import Layer2Policy
    from quant_transport.routes import SourceBlocked

    if type(layer2_policy) is not Layer2Policy or clock is None:
        raise ValueError("WAVE_II_OFFLINE_LAYER2_REQUIRED")
    if type(advisory_policy) is not EventAdvisoryPolicy or advisory_policy.advisory_version != "v2":
        raise ValueError("WAVE_II_V2_POLICY_REQUIRED")
    root = Path(root)
    candidates = tuple(candidates)
    if any(type(item) is not TriageCandidate or item.card.get("evidence") != QA for item in candidates):
        raise ValueError("WAVE_II_SYNTHETIC_CANDIDATES_REQUIRED")

    def clock_ms():
        return clock.sample().wall_ms

    started_ms = clock_ms()
    shadow_routes = {}
    router = RegimeRouter()
    step = FRAME_WIDTH_MS["5m"]
    for item in shadow_inputs:
        if (type(item) is not StrategyEvaluationInput or item.evidence_lane != QA
                or item.source_origin != ORIGIN_FIXTURE or item.drain_only
                or item.bar_cutoff_ms // step * step != tick_ms
                or not 0 <= started_ms - item.cycle_ms < step
                or item.symbol in shadow_routes):
            raise ValueError("WAVE_II_INVALID_SHADOW_INPUT")
        shadow_routes[item.symbol] = asdict(router.route(item))

    approval = layer2_policy.require_approval(started_ms)
    if approval.fixture_port is None:
        raise ValueError("WAVE_II_LOOPBACK_APPROVAL_REQUIRED")
    provider = ReadOnlyAccountContextProvider(root / "wave2_account.sqlite", layer2_policy, clock=clock)
    provider.refresh()
    snapshot = provider.read_snapshot()
    account = snapshot.risk if snapshot is not None else None
    positions = snapshot.position_snapshots if snapshot is not None else ()
    try:
        orders = fetch_open_orders(layer2_policy, provider.store, clock=clock)
    except SourceBlocked:
        orders = None
    if layer2_policy.require_approval(clock_ms()) != approval:
        raise ValueError("WAVE_II_LAYER2_APPROVAL_CHANGED")

    def delivery_check():
        return (layer2_policy.require_approval(clock_ms()) == approval
                and (delivery_authorized() if callable(delivery_authorized) else delivery_authorized) is True)

    now_ms = clock_ms()
    scorecard = ProspectiveScorecard(root / "prospective_scorecard.sqlite")
    assessments = triage_opportunities(
        candidates, tick_ms=tick_ms, now_ms=now_ms, positions=positions, scorecard=scorecard,
    )
    by_id = {item.card["card_id"]: item for item in candidates}
    if len(by_id) != len(candidates):
        raise ValueError("WAVE_II_DUPLICATE_CANDIDATE")
    account_context = snapshot.context if snapshot is not None else LockedAccountContextProvider().read()
    contexts, events, sizing = {}, [], {}
    for assessment in assessments:
        if not assessment.admitted:
            continue
        item = by_id[assessment.source_card_id]
        card, radar = item.card, item.market_context
        bound = classify_candidate_events(card, radar, tick_ms=tick_ms)
        if not bound or any(event.source_lane != QA for event in bound):
            raise ValueError("WAVE_II_SOURCE_BINDING")
        plan = card["plan"]
        instrument, leverage, mmr = (instrument_terms or {}).get(card["symbol"], (None, None, None))
        sized = size_position_fixed_r(
            account=account, positions=positions, open_orders=orders, now_ms=clock_ms(),
            symbol=card["symbol"], direction=plan.get("direction") or card["episode"]["direction"],
            entry_price=plan.get("entry_fill") or plan.get("entry_high"), stop_price=plan.get("hard_stop"),
            instrument=instrument, policy=OwnerRiskPolicy(), instrument_leverage=leverage,
            maintenance_margin_rate=mmr,
        )
        sizing[assessment.source_card_id] = sized.to_json_object()
        contexts[assessment.source_card_id] = {
            "assessment": assessment, "sizing": sized, "account_context": account_context,
            "account_risk": account, "positions": positions, "open_orders": orders.orders if orders else (),
        }
        events.extend(bound)

    bus = EventBus(root / "wave2_candidate_events.sqlite", EventBusPolicy(enabled=True))
    published = bus.publish(events, now_ms=clock_ms())
    gate = EventAdvisoryGate(bus, advisory_policy, backend if backend is not None else FixtureAdvisoryV2Backend())

    def load_card(event):
        item = by_id[event.source_card_id]
        return item.card, item.market_context

    advisories = []
    for _ in range(advisory_policy.max_events_per_cycle):
        result = gate.run_one_v2(
            clock_ms=clock_ms, load_card=load_card,
            load_context=lambda event, *_: contexts[event.source_card_id],
            authorized=provider_authorized, delivery_authorized=delivery_check, retain_watchlist=retain_watchlist,
        )
        if result is None:
            break
        advisories.append(result)
    guardian = PositionGuardian().evaluate(now_ms=clock_ms(), account=account, positions=positions, open_orders=orders)
    critical = [
        gate.emit_critical_alert(alert, clock_ms=clock_ms, delivery_authorized=delivery_check)
        for alert in guardian.alerts if alert.severity == "CRITICAL"
    ]
    return {
        "status": "WAVE_II_OFFLINE_COMPLETE",
        "assessments": [item.to_json_object() for item in assessments],
        "sizing": sizing,
        "events": published,
        "advisories": advisories,
        "guardian": guardian.to_json_object(),
        "critical_delivery": critical,
        **({"shadow_routes": shadow_routes} if shadow_routes else {}),
    }


@contextmanager
def _cycle_telemetry(root, state, tick, now, result):
    from quant_core.admission import read_store
    from quant_core.collection_planner import FULL_FALLBACK
    from quant_core.monitoring_contracts import utc_timestamp
    from quant_core.runtime_telemetry import (
        CycleTelemetry,
        RuntimeTelemetry,
        delivery_counts,
        mem_available_mib,
    )

    since = int(now().timestamp() * 1000)
    started = time.monotonic_ns()
    metrics = {"requests": 0, "weight": 0, "mode": FULL_FALLBACK, "breaker": "UNKNOWN",
               "queue": None, "collecting": False, "bus_metrics": (0, 0, 0)}
    try:
        yield metrics
    finally:
        if metrics["collecting"] and metrics["requests"] is None:
            with suppress(OSError, ValueError, sqlite3.Error):
                with read_store(state / "market_evidence.sqlite") as db:
                    row = db.execute(
                        "SELECT id FROM runs WHERE stage=? AND origin=? AND started_ms BETWEEN ? AND ? "
                        "ORDER BY id DESC LIMIT 1", (STAGE, "PERSONAL_TRANSPORT_V3", since,
                                                     int(now().timestamp() * 1000)),
                    ).fetchone()
                    if row:
                        metrics["requests"], metrics["weight"] = db.execute(
                            "SELECT count(*),coalesce(sum(weight),0) FROM debits WHERE scan=?", (row["id"],),
                        ).fetchone()
                        planned = db.execute(
                            "SELECT detail FROM telemetry WHERE scan=? AND code='collection_plan'", (row["id"],),
                        ).fetchone()
                        if planned:
                            metrics["mode"] = json.loads(planned[0])
                    if metrics.get("proxy_uri"):
                        breaker = db.execute("SELECT value FROM settings WHERE key=?",
                                             ("proxy_breaker:" + metrics["proxy_uri"],)).fetchone()
                        metrics["breaker"] = json.loads(breaker[0])[0] if breaker else "CLOSED"
        if metrics["queue"] is not None:
            with suppress(OSError, ValueError, sqlite3.Error):
                metrics["bus_metrics"] = metrics["queue"].cycle_metrics(
                    now_ms=int(now().timestamp() * 1000), since_ms=since,
                )
        depth, oldest, calls = metrics["bus_metrics"]
        try:
            RuntimeTelemetry(root / "runtime_telemetry.sqlite").record(CycleTelemetry(
                utc_timestamp(tick), (time.monotonic_ns() - started) // 1_000_000,
                metrics["requests"], metrics["weight"], metrics["mode"], metrics["breaker"],
                depth, oldest, calls, delivery_counts(result["delivery"]), mem_available_mib(),
            ))
        except (OSError, ValueError, sqlite3.Error):
            result["telemetry_error"] = "RUNTIME_TELEMETRY_WRITE_FAILED"



def _run_v2(
    *,
    timer_unit_path=None,
    expected_cadence=CADENCE_V2,
    field=False,
    systemd_runner=None,
    now=None,
    clock=None,
    approval_path=None,
    state_dir=None,
    release_manifest_path=RELEASE_MANIFEST,
    expected_uid=None,
    call=None,
    release_verifier=verify_runtime_release,
):
    """Use the same immutable scan, transitions and exact-card sender for both modes."""
    from quant_agent_bridge.account_context_provider import layer2_account_provider
    from quant_agent_bridge.candidate_events import scan_candidate_events
    from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
    from quant_agent_bridge.proactive_analysis import delivery_selection, enqueue_scan, plan_scan
    from quant_core.cli import (
        private_state,
        read_s9_product_activation,
        s9_market_publication,
        scan_lock,
    )
    from quant_core.collector import GENUINE
    from quant_core.event_bus import EventBus, EventBusPolicy
    from quant_core.radar_runtime import active_symbols, radar_state_path
    from quant_core.radar_snapshot import prune_card_context
    from quant_core.reader import CoreJournalReader
    from quant_core.strategy_journal_v2 import (
        TERMINAL_COMPLETED_CYCLE_STATUSES,
        CycleReceiptReaderV2,
        cycle_receipt_store_path,
    )
    from quant_transport.budget import boot_id
    from quant_transport.clock import Sample, SystemClock
    from quant_transport.layer2 import Layer2Policy
    from quant_transport.routes import SYMBOLS

    policy = load_sibling("cadence_policy")
    now_fn = clock if clock else lambda: now if now is not None else datetime.now(timezone.utc)
    normal_minutes, active_minutes = RECURRING_CADENCES[expected_cadence]

    def current_tick():
        return policy.current_tick(now_fn(), normal_minutes=normal_minutes, active_minutes=active_minutes)

    tick_info = current_tick()
    if not field and tick_info is None:
        return {"scan": "SKIPPED_OUTSIDE_TICK_WINDOW"}
    state_dir = Path(STATE) if state_dir is None else state_dir
    call = invoke if call is None else call
    uid = EXPECTED_APPROVAL_UID if expected_uid is None else expected_uid

    def approve():
        check_environment()
        if field:
            return validate_field_approval(
                approval_path or APPROVAL.with_name("owner-v2-field.json"), state_dir=state_dir,
                release_path=release_manifest_path, now=now_fn(),
                runner=systemd_runner or _default_systemd_runner, expected_uid=uid,
            )
        return validate_approval(
            approval_path=approval_path, config_path=state_dir / "config.json",
            now=now_fn(), expected_uid=expected_uid, expected_cadence=expected_cadence,
            timer_unit_path=timer_unit_path, verify_systemd_timer=True, systemd_runner=systemd_runner,
            release_manifest_path=release_manifest_path,
        )

    initial = approve()
    if field and (tick_info is None or tick_info[:2] != (initial.tick_ms, "NORMAL")):
        raise ApprovalError("FIELD_TICK_WINDOW_CLOSED")
    tick, kind, summary = tick_info
    result = {"tick_ms": tick, "kind": "FIELD_V2" if field else kind, "summary": summary,
              "network_plan": "FULL_FALLBACK",
              "analysis": "NOT_AUTHORIZED" if field else "SUPPRESSED_NO_SCAN" if summary else "NOT_PLANNED",
              "attempts": 0, "cards": [], "contexts": [], "delivery": []}
    if field:
        result.update(approval_id=initial.approval_id, purpose="BOUNDED_FIELD_EVIDENCE")
    activation = read_s9_product_activation(state_dir)
    root = private_state(radar_state_path(state_dir))

    with scan_lock(root), _cycle_telemetry(root, state_dir, tick, now_fn, result) as telemetry:
        if approve() != initial:
            raise ApprovalError("V2 dispatch binding changed")
        if read_s9_product_activation(state_dir) != activation:
            raise ApprovalError("S9_ACTIVATION_CHANGED")
        ledger = policy.TickLedger(root / "recurrence.sqlite")
        result["reconciled_delivery"] = _reconcile_alerts(ledger, state_dir, initial.approved_destination)
        journal = state_dir / "decision.sqlite"
        from quant_core.radar_journal import radar_reader_from_env

        fast_reader = radar_reader_from_env(state_dir) if activation is None and not field else None
        reader = (fast_reader or CoreJournalReader(journal)) if journal.exists() else None
        prepare_started = time.monotonic()
        previous = (fast_reader.previous_cards() if fast_reader is not None else reader.cards()) if reader else []
        result["journal_prepare_ms"] = round((time.monotonic() - prepare_started) * 1000)
        if fast_reader is not None and reader is not None:
            result["journal_checkpoint_mode"] = fast_reader.verification_source
        stamp = SystemClock().sample()
        current_ms = int(now_fn().timestamp() * 1000)
        if current_tick() != tick_info:
            return result | {"scan": "SKIPPED_OUTSIDE_TICK_WINDOW"}
        if activation is not None:
            result["analysis"] = "NOT_AUTHORIZED"
            approved = _s9_radar_approval(activation, initial, release_manifest_path, now_fn())
            receipt_path = cycle_receipt_store_path(activation.shadow_root)
            cycle_reader = CycleReceiptReaderV2(receipt_path) if os.path.lexists(receipt_path) else None

            def revalidate_s9():
                if (approve() != initial or read_s9_product_activation(state_dir) != activation
                        or _s9_radar_approval(activation, initial, release_manifest_path, now_fn()) != approved):
                    raise ApprovalError("S9_RADAR_BINDING_CHANGED")
                return approved

            if cycle_reader is not None:
                pending = cycle_reader.latest_unresolved_cycle()
                if pending is not None:
                    release_verifier(release_manifest_path, initial.release_manifest_sha256)
                    recovered = _recover_s9(
                        activation, cycle_reader, pending, revalidate=revalidate_s9, now=now_fn,
                        normal_minutes=normal_minutes,
                    )
                    revalidate_s9()
                    return result | {"scan": recovered.cycle_status, "s9_cycle_id": recovered.cycle_id,
                                     "s9_cycle_receipt_id": recovered.cycle_receipt_id}
                ids = {cid for receipt in cycle_reader.latest_by_cycle().values()
                       if receipt["status"] in TERMINAL_COMPLETED_CYCLE_STATUSES
                       for cid in receipt["production_card_ids_deduped"]}
                previous = [card for card in previous if card["card_id"] in ids]
            else:
                previous = []
        preflight = load_sibling("preflight_radar")
        config = preflight._check_personal_config(state_dir, STAGE, expected_uid=uid, now_ms=current_ms)
        if config["status"] != "PASS" or config["config_sha256"] != initial.config_sha256:
            return result | {"scan": "CONFIG_PREFLIGHT_BLOCKED"}
        universe = config.get("symbols", SYMBOLS)
        telemetry["proxy_uri"] = config.get("proxy_uri")
        if config.get("transport_mode") == "DIRECT":
            telemetry["breaker"] = "DISABLED"
        if "layer2_status" in config:
            result["layer2_status"] = config["layer2_status"]
        active = active_symbols(previous, current_ms, symbols=universe) if kind == "ACTIVE" else None
        if active and activation is not None:
            planned = {sym for slot in (approved.selection.eligible, *approved.selection.drain)
                       if slot.lane == "ELIGIBLE" for sym in slot.symbols}
            active = tuple(sym for sym in active if sym in planned)
        if kind == "ACTIVE" and not active:
            state = ledger.reserve(tick, {}, initial.daily_limits, skip="SKIPPED_NO_ACTIVE")
            return result | {"scan": state}

        release_verifier(release_manifest_path, initial.release_manifest_sha256)
        cost = policy.plan_cost(tick, config["assumed_debit_d"], universe)
        if field and (cost["requests"] > 39 or cost["weight"] > initial.max_weight):
            return result | {"scan": "FIELD_BUDGET_BLOCKED"}
        guard = preflight._check_budget_and_headroom(
            state_dir, config, boot=boot_id(), wall_ms=current_ms, mono_ms=stamp.mono_ms,
            planned_families=cost["families"],
        )
        field_id = initial.approval_id if field else None
        if guard["status"] != "PASS":
            state = ledger.reserve(tick, {}, initial.daily_limits, skip="TRANSPORT_GUARD", field_id=field_id)
            return result | {"scan": state, "guard": guard["errors"]}
        if cost["requests"] != config["planned_requests"] or cost["weight"] != config["planned_weight"]:
            raise ApprovalError("V2 plan cost mismatch")
        if approve() != initial or current_tick() != tick_info:
            raise ApprovalError("V2 dispatch binding changed")
        state = ledger.reserve(tick, cost, initial.daily_limits, field_id=field_id)
        if state != "RESERVED":
            return result | {"scan": state}
        result["reservation"] = {"requests": cost["requests"], "weight": cost["weight"], "retry": 0}
        s9_binding = None
        telemetry.update(collecting=True, requests=None, weight=None)
        try:
            if activation is None:
                scan = call("quant", "scan", "--live", "--stage", STAGE, "--yes", "--radar-v2",
                            "--radar-tick-ms", str(tick), "--radar-config-sha256", initial.config_sha256,
                            *(("--radar-normal-minutes", str(normal_minutes)) if normal_minutes != 15 else ()))
            else:
                def check_collection():
                    revalidate_s9()
                    if os.path.lexists(receipt_path) and CycleReceiptReaderV2(receipt_path).latest_unresolved_cycle():
                        raise ApprovalError("S9_UNRESOLVED_CYCLE")

                scan, s9_binding = _produce_s9(
                    activation, tick=tick, symbols=active, initial=initial, revalidate=check_collection, now=now_fn,
                )
                result.update(s9_cycle_id=s9_binding.cycle_id, s9_cycle_receipt_id=scan["s9_cycle_receipt_id"])
        except (OSError, TypeError, ValueError, subprocess.CalledProcessError, ApprovalError) as exc:
            if activation is not None:
                return result | {"scan": "FAILED_RESERVED", "attempts": "UNKNOWN",
                                 "s9_error": getattr(exc, "code", type(exc).__name__)}
            return result | {"scan": "FAILED_RESERVED", "attempts": "UNKNOWN"}
        radar = scan.get("radar_v2") or {}
        if isinstance(radar, dict) and radar.get("scan") == "SKIPPED_NO_ACTIVE":
            return result | {"scan": "SKIPPED_NO_ACTIVE_AT_SCAN_LOCK"}
        card_ids = scan.get("card_ids")
        from quant_core.collection_planner import CACHE_MODES, FULL_FALLBACK

        mode = scan.get("cache_mode", FULL_FALLBACK)
        requests, weight = scan.get("attempts"), scan.get("total_weight")
        source = None
        if "cache_mode" in scan:
            try:
                source = s9_market_publication(state_dir, scan["scan"])
                if (source["attempts"] != requests or source["total_weight"] != weight
                        or source["collection"]["mode"] != mode or source["retry"] != 0):
                    raise ValueError("RADAR_COLLECTION_BINDING")
            except (ValueError, OSError, KeyError, sqlite3.Error):
                return result | {"scan": "RESULT_BINDING_FAILED", "attempts": "UNVERIFIED"}
        reported_errors = scan.get("symbol_errors", {})
        partial = kind == "ACTIVE" or activation is not None or bool(reported_errors)
        if (
            scan.get("stage") != STAGE or scan.get("lane") != GENUINE or scan.get("retry") != 0
            or mode not in CACHE_MODES or type(requests) is not int or type(weight) is not int
            or not 0 < requests <= cost["requests"] or not 0 < weight <= cost["weight"]
            or (source is None and (requests != cost["requests"] or weight != cost["weight"]))
            or not isinstance(radar, dict) or radar.get("scan") != "PUBLISHED" or not isinstance(card_ids, list)
            or not isinstance(reported_errors, dict) or not reported_errors.keys() <= set(universe)
            or not (1 if partial else len(universe)) <= len(card_ids) <= len(universe)
            or any(not isinstance(cid, str) or not CARD_ID.fullmatch(cid) for cid in card_ids)
            or len(card_ids) != len(set(card_ids))
            or not isinstance(radar.get("cards"), list)
            or any(not isinstance(entry, dict) for entry in radar["cards"])
            or [entry.get("card_id") for entry in radar["cards"]] != card_ids
        ):
            return result | {"scan": "RESULT_BINDING_FAILED", "attempts": "UNVERIFIED"}
        result["attempts"] = requests
        result["network_plan"] = mode
        telemetry.update(requests=requests, weight=weight, mode=mode,
                         breaker=scan.get("proxy_breaker_state", telemetry["breaker"]))
        reader = fast_reader or CoreJournalReader(journal)
        cards = [reader.card(cid) for cid in card_ids]
        if any(card is None or card.get("symbol") not in universe or card["symbol"] in reported_errors
               or (card.get("evaluation_receipt") or {}).get("source_scan_id") != scan["scan"] for card in cards
               ) or len({card["symbol"] for card in cards}) != len(cards):
            return result | {"scan": "JOURNAL_BINDING_FAILED"}
        result.update(scan="PUBLISHED", cards=card_ids, contexts=radar["cards"])
        # Publish the generation only after the scan has returned its journal-bound
        # cards. The V3 observer never creates READY from a partly updated journal.
        if activation is None and not field and cards:
            from quant_agent_bridge.publication_manifest import (
                MANIFEST_DB_NAME,
                PublicationManifestStore,
            )
            from quant_transport.routes import DAILY_USE_SYMBOLS

            expected = tuple(universe)
            if set(expected) == set(DAILY_USE_SYMBOLS):
                expected = DAILY_USE_SYMBOLS
            try:
                manifest = PublicationManifestStore(state_dir / MANIFEST_DB_NAME).publish_cards(
                    cards, expected_symbols=expected,
                )
                result["advisory_publication"] = {
                    "generation_id": manifest["generation_id"], "status": manifest["status"],
                    "expected_symbols": manifest["expected_symbols"],
                    "completed_symbols": manifest["completed_symbols"],
                }
            except (OSError, ValueError, KeyError, sqlite3.Error):
                result["advisory_publication"] = {"status": "PUBLICATION_INCOMPLETE"}
        if reported_errors:
            result["symbol_errors"] = reported_errors
        from quant_core.admission import CausalAdapter
        from quant_core.model import DecisionError
        from quant_core.prospective_scorecard import ProspectiveScorecard

        try:
            if source is not None and any(card["evaluation_receipt"].get("source_publication_sha256")
                                          != source["publication_sha256"] for card in cards):
                raise ValueError("SCORECARD_PUBLICATION_BINDING")
            scorecard = ProspectiveScorecard(root / "prospective_scorecard.sqlite")
            result["prospective_samples_captured"] = scorecard.capture_cards(cards, tick_ms=tick)
        except (OSError, ValueError, sqlite3.Error):
            return result | {"scan": "SCORECARD_CAPTURE_FAILED"}
        if journal.exists() and (state_dir / "market_evidence.sqlite").exists():
            adapter = CausalAdapter(state_dir / "market_evidence.sqlite")
            qualified = {card["symbol"] for card in cards}

            def load_bars(symbol):
                if symbol not in qualified:
                    return None
                return adapter.read(symbol, scan=scan["scan"]).bars["5m"]

            try:
                observed_ms = scan.get("as_of_ms", int(now_fn().timestamp() * 1000))
                result["prospective_outcomes_completed"] = scorecard.observe_expired(
                    observed_ms=observed_ms, load_bars=load_bars,
                )
            except (OSError, DecisionError, ValueError, sqlite3.Error):
                result["prospective_outcomes_error"] = "SCORECARD_OBSERVATION_FAILED"
        event_policy = EventBusPolicy.parse(config.get("event_bus", {}))
        if event_policy.enabled:
            telemetry["bus_metrics"] = (None, None, None)
        advisory_policy = EventAdvisoryPolicy.parse(config.get("event_advisory", {}))
        events = ()
        horizon_cards, horizon_contexts = {}, {}
        if event_policy.enabled:
            class AccountReadClock:
                def sample(self):
                    return Sample(int(now_fn().timestamp() * 1000), SystemClock().sample().mono_ms)

            account_provider = layer2_account_provider(
                root / "account_context.sqlite", Layer2Policy.parse(config.get("layer2", {})),
                clock=AccountReadClock(), symbols=universe,
            )
            try:
                if approve() != initial:
                    raise ApprovalError("V2 event bus binding changed")
                source = source if source is not None else s9_market_publication(state_dir, scan["scan"])
                if (source["attempts"] != requests or source["total_weight"] != weight
                        or source["retry"] != 0 or any(
                            card["evaluation_receipt"].get("source_publication_sha256") != source["publication_sha256"]
                            for card in cards
                        )):
                    raise ApprovalError("V2_EVENT_PUBLICATION_BINDING")
                events = scan_candidate_events(root, cards, previous, tick_ms=tick, symbols=universe)
                if not field and activation is None and "owner_advisory" in config:
                    try:
                        horizon = load_sibling("horizon_advisory")
                        owner, terms = horizon.parse_owner_advisory(config["owner_advisory"], universe)
                        advisory_ms = int(now_fn().timestamp() * 1000)
                        if horizon.active_owner_grant(owner, advisory_ms) and approve() == initial:
                            account = account_provider.read_snapshot() if hasattr(account_provider, "read_snapshot") else None
                            summary_horizon, horizon_cards, horizon_contexts, horizon_events = horizon.plan_horizon_advisories(
                                state_dir, root, ledger, cards, source, policy=owner, terms=terms,
                                account=account, tick=tick, now_ms=advisory_ms,
                                max_events=advisory_policy.max_events_per_cycle,
                            )
                            result["multi_horizon_advisory"] = summary_horizon
                            events = (*events, *horizon_events)
                    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
                        result["multi_horizon_advisory_error"] = getattr(exc, "code", type(exc).__name__)
                if horizon_contexts and approve() != initial:
                    raise ApprovalError("V13_ADVISORY_APPROVAL_CHANGED")
                bus = EventBus(root / "candidate_events.sqlite", event_policy)
                telemetry["queue"] = bus
                result["candidate_events"] = bus.publish(events, now_ms=int(now_fn().timestamp() * 1000))
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                result["candidate_events_error"] = getattr(exc, "code", type(exc).__name__)
            else:
                native = advisory_policy.native_provider is not None
                if advisory_policy.enabled and (not native or (not field and activation is None)):
                    def authorize_advisory():
                        if activation is not None:
                            revalidate_s9()
                        return approve() == initial

                    try:
                        allowed_cards = set(card_ids) | {card["card_id"] for card in previous}

                        key = "event_advisory_native" if native else "event_advisory_dry_run"
                        result[key] = _run_event_advisory(
                            bus, advisory_policy, root, reader, allowed_cards, universe,
                            authorized=authorize_advisory, clock_ms=lambda: int(now_fn().timestamp() * 1000),
                            account_provider=account_provider, events=events, tick=tick,
                            horizon_cards=horizon_cards, horizon_contexts=horizon_contexts,
                        )
                    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                        result["event_advisory_error"] = getattr(exc, "code", type(exc).__name__)
        try:
            prune_card_context(root, now_ms=int(now_fn().timestamp() * 1000))
        except (OSError, ValueError) as exc:
            result["context_prune_error"] = getattr(exc, "code", type(exc).__name__)
        try:
            plan = plan_scan(root, previous=previous, cards=cards, tick_ms=tick, summary=summary,
                             now_ms=int(now_fn().timestamp() * 1000), symbols=universe)
        except ValueError:
            return result | {"decision": "SUPPRESSED_STALE_OR_UNBOUND", "analysis": "NOT_ENQUEUED"}
        unified_mode = advisory_policy.render_mode == "UNIFIED_PREMIUM_V4"
        demonstrate = field_id if field and initial.demonstrate_no_setup else None
        selection = delivery_selection(
            plan, cards, field_id=demonstrate, include_summary=not field, aggregate_summary=unified_mode,
        )
        def approve_delivery():
            if activation is not None:
                revalidate_s9()
            return approve()

        native_receipts = result.get("event_advisory_native", ())
        native_advisories = [row["advisory"] for row in native_receipts if row.get("card_a_delivery_ready")
                             and row.get("advisory") is not None]
        if unified_mode and s9_binding is None:
            from quant_agent_bridge.context_reader import read_card_context
            from quant_agent_bridge.event_advisory import validate_event_advisory_v2
            from quant_agent_bridge.facade import positive_timestamp, source_as_of
            from quant_core.model import digest
            from quant_core.monitoring_contracts import utc_milliseconds

            result["delivery"] = []
            by_event_id = {event.event_id: event for event in events}
            by_card_id_events = {}
            for event in events:
                if event.source_card_id not in horizon_contexts and event.source_card_id not in by_card_id_events:
                    by_card_id_events[event.source_card_id] = event
            by_card_id = {card["card_id"]: card for card in cards}
            receipt_by_card_id = {}
            for row in native_receipts:
                adv_obj = row.get("advisory")
                cid = adv_obj.get("source_card_id") if isinstance(adv_obj, dict) else None
                if cid is None:
                    ev_obj = by_event_id.get(row.get("event_id"))
                    cid = ev_obj.source_card_id if ev_obj is not None else None
                if cid is not None and cid not in horizon_contexts:
                    existing = receipt_by_card_id.get(cid)
                    if existing is None or (row.get("card_a_delivery_ready") and not existing.get("card_a_delivery_ready")):
                        receipt_by_card_id[cid] = row

            unified_targets = []
            seen_unified_ids = set()
            for card, sel_events in selection:
                cid = card["card_id"]
                seen_unified_ids.add(cid)
                unified_targets.append((card, sel_events, receipt_by_card_id.get(cid)))
            for row in native_receipts:
                adv_obj = row.get("advisory")
                if (row.get("card_a_delivery_ready")
                        and row.get("render_mode") == "UNIFIED_PREMIUM_V4"
                        and isinstance(adv_obj, dict)):
                    cid = adv_obj.get("source_card_id")
                    ev_id = adv_obj.get("event_id") or row.get("event_id")
                    if cid and cid not in horizon_contexts and cid not in seen_unified_ids and cid in by_card_id:
                        seen_unified_ids.add(cid)
                        receipt_events = (
                            [{"id": digest(["UNIFIED_V4_RECEIPT", cid, ev_id]), "code": "UNIFIED_RECEIPT"}]
                            if isinstance(ev_id, str) and ev_id else []
                        )
                        unified_targets.append((by_card_id[cid], receipt_events, row))

            if unified_targets:
                sender = _radar_feishu_sender(
                    state_dir,
                    expected_config_sha256=initial.config_sha256,
                    approved_destination=initial.approved_destination,
                    expected_uid=uid,
                )
                result["unified_opportunity_delivery"] = []
                stopped = False
                for card, sel_events, receipt in unified_targets:
                    cid = card["card_id"]
                    if stopped:
                        result["unified_opportunity_delivery"].append({
                            "card_id": cid,
                            "render_mode": "UNIFIED_PREMIUM_V4",
                            "status": "NOT_ATTEMPTED",
                            "delivery_status": "NOT_ATTEMPTED",
                        })
                        continue
                    try:
                        if approve_delivery() != initial:
                            raise ApprovalError("V2 delivery binding changed")
                    except (OSError, ValueError, RuntimeError):
                        result["unified_opportunity_delivery"].append({
                            "card_id": cid,
                            "render_mode": "UNIFIED_PREMIUM_V4",
                            "status": "APPROVAL_CHANGED",
                            "delivery_status": "APPROVAL_CHANGED",
                        })
                        stopped = True
                        continue
                    reserved_state = {"attempt": None, "card_digest": None}
                    try:
                        ctx = read_card_context(root, card, card_lane="GENUINE", symbols=universe)
                        advisory_obj, matched_event, delivery_label, advisory_note = _resolve_v4_advisory_state(
                            card=card,
                            ctx=ctx,
                            receipt=receipt,
                            raw_event=by_card_id_events.get(cid),
                            by_event_id=by_event_id,
                            advisory_policy=advisory_policy,
                            event_policy_enabled=event_policy.enabled,
                            candidate_events=result.get("candidate_events"),
                            advisory_error=result.get("event_advisory_error"),
                            candidate_events_error=result.get("candidate_events_error"),
                        )
                        if matched_event is not None:
                            deadline_ms = utc_milliseconds(matched_event.tick_utc) + advisory_policy.max_event_age_seconds * 1000
                        else:
                            as_of = source_as_of(card)
                            deadline_ms = (
                                as_of + 240_000
                                if positive_timestamp(as_of)
                                else tick + advisory_policy.max_event_age_seconds * 1000
                            )

                        def reserve_before_send(delivery_key):
                            if not sel_events:
                                return True
                            attempt, _ = ledger.reserve_alert(
                                delivery_key.receive_id,
                                delivery_key.card_id,
                                delivery_key.card_digest,
                                sel_events,
                            )
                            if attempt is None:
                                return False
                            reserved_state["attempt"] = attempt
                            reserved_state["card_digest"] = delivery_key.card_digest
                            return True

                        sent = sender.send_unified_opportunity(
                            card=card,
                            market_context=ctx,
                            event=matched_event,
                            advisory=advisory_obj,
                            delivery_label=delivery_label,
                            advisory_note=advisory_note,
                            expected_receive_id=initial.approved_destination,
                            expected_config_sha256=initial.feishu_config_sha256,
                            authorized=lambda: approve_delivery() == initial,
                            clock_ms=lambda: int(now_fn().timestamp() * 1000),
                            deadline_ms=deadline_ms,
                            before_send=reserve_before_send,
                        )
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.Error):
                        sent = {
                            "card_id": cid,
                            "render_mode": "UNIFIED_PREMIUM_V4",
                            "status": "NOT_SENT",
                            "delivery_status": "NOT_SENT",
                        }
                    if reserved_state["attempt"] is not None:
                        finish_state = sent["status"]
                        if finish_state not in {"SENT", "ALREADY_SENT", "FAILED"}:
                            finish_state = (
                                _outbox_status(
                                    state_dir,
                                    initial.approved_destination,
                                    cid,
                                    reserved_state["card_digest"],
                                )
                                or "UNKNOWN_DELIVERY"
                            )
                            if sent["status"] == "NOT_SENT":
                                sent = {
                                    "card_id": cid,
                                    "render_mode": "UNIFIED_PREMIUM_V4",
                                    "status": finish_state,
                                    "delivery_status": "SENT" if finish_state == "SENT" else "NOT_SENT",
                                }
                        ledger.finish_alert(reserved_state["attempt"], finish_state, "V4_UNIFIED")
                    result["unified_opportunity_delivery"].append(sent)
                    if sent["status"] not in {"SENT", "ALREADY_SENT", "SKIPPED"}:
                        stopped = True
        else:
            fallback_cards = {
                row["source_card_id"] for row in native_advisories
                if row["verification_status"] == "REJECTED_FALLBACK"
            }
            result["delivery"] = _deliver_alerts(
                ledger, state_dir, selection, initial, approve_delivery, call, s9_binding=s9_binding,
                **({"fallback_cards": fallback_cards} if fallback_cards else {}),
            )
            if native_advisories and not unified_mode:
                result["event_advisory_delivery"] = _deliver_native_advisories(
                    native_advisories, events, state_dir, initial, approve_delivery,
                    result["delivery"], max_age_seconds=advisory_policy.max_event_age_seconds,
                    clock_ms=lambda: int(now_fn().timestamp() * 1000),
                )
        if horizon_contexts and (native_receipts or unified_mode):
            from quant_agent_bridge.event_advisory import validate_event_advisory_v2
            from quant_core.monitoring_contracts import utc_milliseconds

            by_event_id = {event.event_id: event for event in events}
            by_horizon_card_event = {
                event.source_card_id: event for event in events if event.source_card_id in horizon_contexts
            }
            sender = _radar_feishu_sender(
                state_dir,
                expected_config_sha256=initial.config_sha256,
                approved_destination=initial.approved_destination,
                expected_uid=uid,
            )
            result["multi_horizon_delivery"] = []
            if not unified_mode:
                for receipt in native_receipts:
                    advisory = receipt.get("advisory")
                    if (not receipt.get("card_a_delivery_ready") or advisory is None
                            or advisory["source_card_id"] not in horizon_contexts):
                        continue
                    event = by_event_id[advisory["event_id"]]
                    card, context = horizon_cards[event.source_card_id]
                    binding = horizon_contexts[event.source_card_id]
                    try:
                        sent = sender.send_horizon_advisory(
                            event, card, context, validate_event_advisory_v2(advisory),
                            metadata=binding["advisory_metadata"], owner_policy=binding["authoritative_policy"],
                            sizing=binding["binding_sizing"], expected_receive_id=initial.approved_destination,
                            expected_config_sha256=initial.feishu_config_sha256,
                            authorized=lambda: approve_delivery() == initial and read_s9_product_activation(state_dir) is None,
                            clock_ms=lambda: int(now_fn().timestamp() * 1000),
                            deadline_ms=min(card["episode"]["expires_at_ms"],
                                            utc_milliseconds(event.tick_utc) + advisory_policy.max_event_age_seconds * 1000),
                            render_mode=advisory_policy.render_mode,
                            risk_policy=binding.get("risk_policy"),
                            instrument_leverage=binding.get("instrument_leverage"),
                            router_state=binding.get("router_state"),
                        )
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        sent = {"card_id": event.source_card_id, "status": "NOT_SENT"}
                    result["multi_horizon_delivery"].append(sent)
                    if sent["status"] not in {"SENT", "ALREADY_SENT"}:
                        break
            else:
                hz_suppressed_reasons = {
                    "ADVISORY_ELIGIBILITY_VETOED", "EVENT_STALE", "DELIVERY_AUTHORITY_CHANGED",
                    "SOURCE_BINDING", "ASSESSMENT_UNVERIFIED",
                }
                hz_receipt_by_card = {}
                for receipt in native_receipts:
                    adv_obj = receipt.get("advisory")
                    cid = adv_obj.get("source_card_id") if isinstance(adv_obj, dict) else None
                    if cid is None:
                        ev_obj = by_event_id.get(receipt.get("event_id"))
                        cid = ev_obj.source_card_id if ev_obj is not None else None
                    if cid in horizon_contexts:
                        existing = hz_receipt_by_card.get(cid)
                        if existing is None or (receipt.get("card_a_delivery_ready") and not existing.get("card_a_delivery_ready")):
                            hz_receipt_by_card[cid] = receipt
                for cid, binding in horizon_contexts.items():
                    event = by_horizon_card_event.get(cid)
                    if event is None or cid not in horizon_cards:
                        continue
                    receipt = hz_receipt_by_card.get(cid)
                    if (isinstance(receipt, dict) and not receipt.get("card_a_delivery_ready")
                            and receipt.get("reason") in hz_suppressed_reasons):
                        continue
                    card, context = horizon_cards[cid]
                    advisory_obj, _, delivery_label, advisory_note = _resolve_v4_advisory_state(
                        card=card,
                        ctx=context,
                        receipt=receipt,
                        raw_event=event,
                        by_event_id=by_event_id,
                        advisory_policy=advisory_policy,
                        event_policy_enabled=event_policy.enabled,
                        candidate_events=result.get("candidate_events"),
                        advisory_error=result.get("event_advisory_error"),
                        candidate_events_error=result.get("candidate_events_error"),
                    )
                    try:
                        sent = sender.send_horizon_advisory(
                            event, card, context, advisory_obj,
                            metadata=binding["advisory_metadata"], owner_policy=binding["authoritative_policy"],
                            sizing=binding["binding_sizing"], expected_receive_id=initial.approved_destination,
                            expected_config_sha256=initial.feishu_config_sha256,
                            authorized=lambda: approve_delivery() == initial and read_s9_product_activation(state_dir) is None,
                            clock_ms=lambda: int(now_fn().timestamp() * 1000),
                            deadline_ms=min(card["episode"]["expires_at_ms"],
                                            utc_milliseconds(event.tick_utc) + advisory_policy.max_event_age_seconds * 1000),
                            render_mode=advisory_policy.render_mode,
                            delivery_label=delivery_label,
                            advisory_note=advisory_note,
                            risk_policy=binding.get("risk_policy"),
                            instrument_leverage=binding.get("instrument_leverage"),
                            router_state=binding.get("router_state"),
                        )
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        sent = {"card_id": event.source_card_id, "status": "NOT_SENT"}
                    result["multi_horizon_delivery"].append(sent)
                    if sent["status"] not in {"SENT", "ALREADY_SENT"}:
                        break
        if unified_mode and summary and not field:
            # Isolated aggregate 4H ALL-SYMBOL summary: never suppresses independent candidate or critical alerts.
            from quant_agent_bridge.context_reader import read_card_context
            from quant_agent_bridge.market_summary_view import (
                SUMMARY_MAX_AGE_MS,
                build_market_summary_view,
                extract_causal_4h_change_from_bars,
            )

            try:
                contexts_by_symbol = {
                    card["symbol"]: read_card_context(root, card, card_lane="GENUINE", symbols=universe)
                    for card in cards
                }
                causal_4h_changes = {}
                if (state_dir / "market_evidence.sqlite").exists():
                    summary_adapter = CausalAdapter(state_dir / "market_evidence.sqlite")
                    for card in cards:
                        sym = card["symbol"]
                        rcpt = card.get("evaluation_receipt") or {}
                        try:
                            market = summary_adapter.read(sym, scan=scan["scan"])
                            if (market.source.get("source_publication_sha256") != rcpt.get("source_publication_sha256")
                                    or market.cutoff_ms != rcpt.get("bar_cutoff_venue_ms")):
                                continue
                            bars_4h = market.bars.get("4h", ())
                            ch = extract_causal_4h_change_from_bars(
                                bars_4h,
                                bar_cutoff_ms=rcpt.get("bar_cutoff_venue_ms"),
                                as_of_ms=rcpt.get("source_published_venue_ms"),
                                source_publication_sha256=rcpt.get("source_publication_sha256"),
                            )
                            if ch is not None:
                                causal_4h_changes[sym] = ch
                        except (OSError, DecisionError, ValueError, sqlite3.Error):
                            pass
                hz_assessment = (result.get("multi_horizon_advisory") or {}).get("horizon_assessment")
                summary_view = build_market_summary_view(
                    configured_symbols=universe,
                    tick_ms=tick,
                    now_ms=int(now_fn().timestamp() * 1000),
                    cards=cards,
                    contexts_by_symbol=contexts_by_symbol,
                    symbol_errors=reported_errors,
                    causal_4h_change_by_symbol=causal_4h_changes,
                    horizon_assessment=hz_assessment,
                    expected_publication_sha256=(source["publication_sha256"] if source is not None else None),
                    config_sha256=initial.config_sha256,
                )
                if not summary_view.deliverable_publication_ready:
                    result["market_summary_delivery"] = {
                        "status": "SKIPPED_NO_VALID_PUBLICATION",
                        "valid_fact_count": summary_view.valid_fact_count,
                    }
                else:
                    summary_sender = _radar_feishu_sender(
                        state_dir,
                        expected_config_sha256=initial.config_sha256,
                        approved_destination=initial.approved_destination,
                        expected_uid=uid,
                    )
                    result["market_summary_delivery"] = summary_sender.send_market_summary(
                        summary_view,
                        config_identity_sha256=initial.config_sha256,
                        expected_receive_id=initial.approved_destination,
                        expected_config_sha256=initial.feishu_config_sha256,
                        authorized=lambda: approve_delivery() == initial,
                        clock_ms=lambda: int(now_fn().timestamp() * 1000),
                        deadline_ms=tick + SUMMARY_MAX_AGE_MS,
                    )
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                result["market_summary_error"] = getattr(exc, "code", type(exc).__name__)
        result["decision"] = ("SELECTED" if (selection or result.get("market_summary_delivery") or result.get("unified_opportunity_delivery")) else "SUPPRESSED_UNCHANGED" if plan["facts"]
                              else "SUPPRESSED_NO_QUALIFIED_DATA")
        if activation is None and (not field or initial.enqueue_analysis):
            try:
                if approve() != initial:
                    raise ApprovalError("V2 analysis queue binding changed")
                result["analysis"] = enqueue_scan(
                    root, plan=plan, release_sha=initial.release_manifest_sha256,
                    destination=initial.approved_destination, now_ms=int(now_fn().timestamp() * 1000),
                )
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                result["analysis"] = "QUEUE_FAILED"
        return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_radar.py",
        description="Run one approved Market Structure Radar scan and deliver only its cards",
        allow_abbrev=False,
    )
    parser.add_argument("--expected-cadence", choices=sorted(ALLOWED_CADENCES))
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--timer-unit", type=Path, default=None)
    mode_group.add_argument("--manual-field-run", action="store_true")
    mode_group.add_argument("--manual-v2-field", action="store_true")
    parser.add_argument("--verify-systemd-timer", action="store_true")
    return parser


def _delivery_failed(result):
    summary = result.get("market_summary_delivery")
    delivered_or_skipped = {"SENT", "ALREADY_SENT", "SKIPPED"}
    return ("event_advisory_error" in result or "multi_horizon_advisory_error" in result
            or bool(result.get("market_summary_error"))
            or any(entry["state"] in {"UNKNOWN_DELIVERY", "FAILED", "APPROVAL_CHANGED"}
                   for entry in result.get("delivery", []))
            or any(entry.get("delivery_status") != "SENT"
                   for entry in result.get("event_advisory_delivery", []))
            or any(entry.get("status") not in {"SENT", "ALREADY_SENT"}
                   for entry in result.get("multi_horizon_delivery", []))
            or any(entry.get("status") not in delivered_or_skipped
                   for entry in result.get("unified_opportunity_delivery", []))
            or (summary is not None and summary.get("status") not in
                delivered_or_skipped | {"SKIPPED_NO_VALID_PUBLICATION"}))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.manual_v2_field:
        if args.expected_cadence is not None or args.verify_systemd_timer:
            parser.error("Manual V2 Field has its own tick and approvals")
        result = run_field()
        print(json.dumps(result, sort_keys=True))
        return int(result["scan"] != "PUBLISHED" or _delivery_failed(result))
    if args.expected_cadence is None:
        parser.error("--expected-cadence is required outside manual V2 Field")
    if args.manual_field_run and args.verify_systemd_timer:
        parser.error("--verify-systemd-timer cannot be combined with --manual-field-run")
    if args.verify_systemd_timer and args.timer_unit is None:
        parser.error("--verify-systemd-timer requires --timer-unit")
    if args.timer_unit is not None and not args.verify_systemd_timer:
        parser.error(
            "--timer-unit requires --verify-systemd-timer for live execution "
            "(offline timer-file validation is preflight-only)"
        )
    if args.expected_cadence in RECURRING_CADENCES:
        if args.timer_unit is None or not args.verify_systemd_timer:
            parser.error("V2 recurrence requires the loaded paired timer")
        cadence_options = {"expected_cadence": args.expected_cadence} if args.expected_cadence != CADENCE_V2 else {}
        from quant_transport.routes import SourceBlocked

        try:
            result = run_recurrence(timer_unit_path=args.timer_unit, **cadence_options)
        except SourceBlocked as exc:
            if exc.code != "ACTIVE_SCAN_LOCKED":
                raise
            print(json.dumps({"scan": "SKIPPED_ACTIVE_SCAN_LOCKED"}))
            return 75
        print(json.dumps(result, sort_keys=True))
        return int(result["scan"] in {"FAILED_RESERVED", "RESULT_BINDING_FAILED", "JOURNAL_BINDING_FAILED",
                                      "CYCLE_RECOVERY_HALTED", "CYCLE_PUBLICATION_BLOCKED"}
                   or "candidate_events_error" in result or "context_prune_error" in result
                   or _delivery_failed(result))
    run(
        expected_cadence=args.expected_cadence,
        timer_unit_path=args.timer_unit,
        manual_field_run=args.manual_field_run,
        verify_systemd_timer=args.verify_systemd_timer,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Market Structure Radar failed. {error}")
