"""Owner approval, timer and committed-release validation for Market Structure Radar."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import subprocess
import sysconfig
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quant_transport.http_entity import strict_json_loads

MAX_JSON_BYTES = 16_384
APPROVAL_SCHEMA = "QUANT_S6_OWNER_APPROVAL_V1"
MAX_RECURRENCE = timedelta(days=365)
RECURRING_SCHEMA = "QUANT_S5_OWNER_RECURRENCE_V2"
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
OPTIONAL_CONFIG_KEYS = frozenset({"symbols", "event_bus", "advisory_v3", "event_advisory", "layer2", "owner_advisory", "client05_callback"})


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


def _parse_strict_json(raw: bytes, label: str) -> dict[str, object]:
    data = strict_json_loads(raw, label=label, reject_duplicates=True)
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
    if not (value.endswith(("Z", "+00:00"))):
        raise ApprovalError(f"Approval field {field} must specify UTC ('Z' or '+00:00')")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ApprovalError(f"Approval field {field} is not valid ISO-8601: {exc}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ApprovalError(f"Approval field {field} must resolve to UTC offset 0")
    return parsed.astimezone(UTC)


def _default_systemd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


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
    config_path: Path,
    *,
    expected_uid: int | None = None,
) -> str:
    """Read the existing personal scan config read-only and return its SHA-256 hex digest."""
    target = config_path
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
    approval_path: Path,
    config_path: Path,
    expected_uid: int,
    config_uid: int | None,
    release_manifest_path: Path,
    load_sibling,
    config_digest,
    loaded_timer_verifier,

    now: datetime | None = None,
    expected_cadence: str | None = None,
    timer_unit_path: Path | None = None,
    verify_systemd_timer: bool | None = None,
    expected_service_unit: str = EXPECTED_SERVICE_UNIT,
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
            loaded_timer_verifier(
                timer_unit_path,
                expected_cadence=expected_cadence or timer_cadence,
                expected_service_unit=expected_service_unit,
                runner=systemd_runner,
            )

    target, uid = approval_path, expected_uid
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

    now_utc = (datetime.now(UTC) if now is None else now).astimezone(UTC)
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
        actual_sha = config_digest(config_path, expected_uid=config_uid)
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


def verify_runtime_release(manifest_path, manifest_pin, *, expected_uid, script_dir, radar_scripts):
    """Verify the binaries and six scheduler scripts of the approved single-HEAD release."""
    raw = _read_regular_file_bytes(
        manifest_path, label="Release manifest", check_owner_uid=expected_uid,
        forbid_group_world_write=True, max_bytes=1_048_576,
    )
    if hashlib.sha256(raw).hexdigest() != manifest_pin:
        raise ApprovalError("V2 release manifest changed")
    manifest = _parse_strict_json(raw, "Release manifest")
    if manifest.get("schema") != "QUANT_S5_UNIFIED_RELEASE_V1":
        raise ApprovalError("V2 release manifest schema")
    if manifest.get("release_profile") != "V15_CORE_4PKG_SINGLE_HEAD" or manifest.get("distribution_set_version") != 3:
        raise ApprovalError("V2 release profile")
    site = Path(sysconfig.get_path("purelib")).resolve()
    pins = manifest.get("python_payloads")
    packages = {"quant_core", "quant_agent_bridge", "quant_runtime", "quant_transport"}
    if not isinstance(pins, dict) or not {f"{name}/__init__.py" for name in packages} <= pins.keys():
        raise ApprovalError("V2 release package pins missing")
    version = manifest.get("release_version")
    payload_roots = packages | {f"{name}-{version}.dist-info" for name in packages}
    if {name.split("/", 1)[0] for name in pins} != payload_roots:
        raise ApprovalError("V2 release package set mismatch")
    assets = manifest.get("managed_assets")
    scripts = tuple(f"{name}.py" for name in radar_scripts)
    if not isinstance(assets, dict) or not all("infrastructure/s6-radar/" + name in assets for name in scripts):
        raise ApprovalError("V2 release script pins missing")
    pinned = [(script_dir, name, assets["infrastructure/s6-radar/" + name]) for name in scripts]
    pinned.extend((site, relative, pin) for relative, pin in pins.items())
    for root, relative, expected in pinned:
        target = root / relative
        if target == root or not target.is_relative_to(root) or ".." in target.parts or target.resolve() != target:
            raise ApprovalError("V2 release asset path invalid")
        data = _read_regular_file_bytes(target, label="Release asset", check_owner_uid=expected_uid,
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


def validate_field_approval(path, *, state_dir, release_path, now, runner, expected_uid, load_sibling):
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
