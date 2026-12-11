"""Protected local scope and a single foreground confirmation."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from .clock import SystemClock
from .http_entity import json_body
from .routes import HOST, SYMBOLS, SourceBlocked, parse_symbols, require, scan_request_limit

SCHEMA = "PERSONAL_SCOPE_V1"
M2_SHA256 = "094780240fb440fc550326fbb3797ee60d26cb9e776374fcbc2c0645818830c6"
SHA = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}")
PROXY = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})")
HOSTILE_SWITCHES = {"QUANT_LIVE", "B5_ENABLED", "QUANT_YES"}
PROXY_VARIABLES = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
DAY_MS = 86_400_000
MAX_SCOPE_BYTES = 16_384
SYSTEM_CA = "SYSTEM_DEFAULT"
STAGES = ("S2_CANARY", "S3_PLAN_A")
DEFAULT_PROXY = "http://127.0.0.1:7897"


def reject_environment(profile=None):
    keys = {key.upper(): value for key, value in os.environ.items() if value}
    require(not any(key.upper() == "SSLKEYLOGFILE" for key in os.environ), "TLS_KEY_LOG_FORBIDDEN")
    require(not (HOSTILE_SWITCHES & keys.keys()), "LIVE_ENVIRONMENT_SWITCH_FORBIDDEN")
    if profile is not None:
        for key, value in os.environ.items():
            if key.upper() in PROXY_VARIABLES and value:
                require(profile.proxy_uri is not None and value == profile.proxy_uri, "AMBIENT_PROXY_CONFLICT")


def fields(value, expected, code):
    require(type(value) is dict and value.keys() == set(expected.split()), code)
    return value


def bounded_int(value, lo, hi, code):
    require(type(value) is int and lo <= value <= hi, code)
    return value


def absolute_path(value):
    require(type(value) is str and value.startswith("/") and "\x00" not in value,
            "ABSOLUTE_PATH_REQUIRED")
    path = Path(value)
    require(path.as_posix() == value and path.anchor == "/" and ".." not in path.parts,
            "CANONICAL_PATH_REQUIRED")
    return path


@contextmanager
def open_directory(path, *, outside_git=False):
    """Walk ancestors with directory FDs and reject symlink substitution."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for child in path.parts[1:]:
            if outside_git:
                check_git_marker(fd)
            next_fd = os.open(child, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if outside_git:
            check_git_marker(fd)
        yield fd
    except OSError as exc:
        raise SourceBlocked("PROTECTED_DIRECTORY_OPEN_FAILED") from exc
    finally:
        os.close(fd)


def check_git_marker(fd):
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise SourceBlocked("SCOPE_INSIDE_GIT_CHECKOUT")


def secure_dir_stat(info):
    require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700, "PRIVATE_DIRECTORY_PERMISSIONS")


def protected_file(path, *, max_bytes=MAX_SCOPE_BYTES, root_owned=False):
    with open_directory(path.parent, outside_git=True) as parent:
        directory = os.fstat(parent)
        secure_dir_stat(directory)
        require(not root_owned or directory.st_uid == directory.st_gid == 0, "PRIVATE_DIRECTORY_PERMISSIONS")
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        except OSError as exc:
            raise SourceBlocked("PROTECTED_SCOPE_OPEN_FAILED") from exc
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1
                    and (not root_owned or before.st_uid == before.st_gid == 0)
                    and stat.S_IMODE(before.st_mode) == 0o600, "PROTECTED_SCOPE_PERMISSIONS")
            data = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
            require(len(data) == before.st_size <= max_bytes and before.st_ctime_ns == after.st_ctime_ns
                    and after.st_nlink == 1, "PROTECTED_SCOPE_CHANGED_OR_OVERSIZE")
            return data


@dataclass(frozen=True)
class TransportProfile:
    mode: str
    proxy_uri: str | None

    @property
    def proxy_port(self) -> int | None:
        return int(self.proxy_uri.rsplit(":", 1)[-1]) if self.proxy_uri else None

    @classmethod
    def parse(cls, value):
        data = fields(value, "mode proxy_uri", "INVALID_TRANSPORT_PROFILE")
        mode, uri = data["mode"], data["proxy_uri"]
        if mode == "DIRECT":
            require(uri is None, "DIRECT_PROXY_FORBIDDEN")
        else:
            require(mode == "EXPLICIT_LOCAL_PROXY" and type(uri) is str, "INVALID_TRANSPORT_PROFILE")
            match = PROXY.fullmatch(uri)
            require(match and 1024 <= int(match[1]) <= 65535, "LOCAL_PROXY_URI_FORBIDDEN")
        return cls(mode, uri)


@dataclass(frozen=True)
class FundingPolicy:
    provenance: str
    assumed_debit_d: int
    official_evidence_sha256: str | None
    owner_policy_note: str | None

    @classmethod
    def parse(cls, value):
        data = fields(value, "provenance assumed_debit_d official_evidence_sha256 owner_policy_note",
                      "INVALID_FUNDING_WEIGHT_POLICY")
        debit = bounded_int(data["assumed_debit_d"], 1, 240, "INVALID_FUNDING_DEBIT")
        provenance, evidence, note = (data[k] for k in ("provenance", "official_evidence_sha256", "owner_policy_note"))
        if provenance == "OFFICIAL_VENDOR_DOCUMENTED_WEIGHT":
            require(type(evidence) is str and SHA.fullmatch(evidence) and note is None, "OFFICIAL_FUNDING_EVIDENCE_REQUIRED")
        else:
            require(provenance == "OWNER_EMPIRICAL_CONSERVATIVE_CAP" and evidence is None and
                    type(note) is str and 0 < len(note.strip()) <= 500 and note.isprintable(),
                    "OWNER_FUNDING_POLICY_NOTE_REQUIRED")
        return cls(provenance, debit, evidence, note)


@dataclass(frozen=True)
class Budget:
    max_requests: int
    max_weight: int
    rolling_requests: int
    rolling_weight: int
    headroom_weight: int

    @classmethod
    def parse(cls, value, symbols=SYMBOLS):
        data = fields(value, "max_requests max_weight rolling_60s headroom_weight", "INVALID_BUDGET")
        rolling = fields(data["rolling_60s"], "requests weight", "INVALID_ROLLING_BUDGET")
        requests = bounded_int(data["max_requests"], 2, scan_request_limit(symbols), "INVALID_SCAN_REQUEST_CAP")
        weight = bounded_int(data["max_weight"], 2, 240, "INVALID_SCAN_WEIGHT_CAP")
        rolling_requests = bounded_int(rolling["requests"], requests, 600, "INVALID_ROLLING_REQUEST_CAP")
        rolling_weight = bounded_int(rolling["weight"], weight, 600, "INVALID_ROLLING_WEIGHT_CAP")
        margin = bounded_int(data["headroom_weight"], 1, 599, "HEADROOM_REQUIRED")
        require(rolling_weight >= weight + margin, "HEADROOM_EXCEEDS_CAPACITY")
        return cls(requests, weight, rolling_requests, rolling_weight, margin)


@dataclass(frozen=True)
class Scope:
    stage: str
    run_id: str
    not_before_ms: int
    expires_ms: int
    transport_profile: TransportProfile
    ca_bundle_path: Path | None
    ca_bundle_sha256: str
    funding: FundingPolicy
    budget: Budget
    sha256: str
    symbols: tuple[str, ...] = SYMBOLS

    def __post_init__(self):
        object.__setattr__(self, "symbols", parse_symbols(self.symbols))

    def require_active(self, now):
        require(self.not_before_ms <= now < self.expires_ms, "SCOPE_INACTIVE")

    @classmethod
    def load(cls, path, now):
        raw = protected_file(absolute_path(path))
        data = json_body(raw)
        required = (
            "schema live_permitted stage run_id not_before_ms expires_ms transport_profile "
            "ca_bundle_path ca_bundle_sha256 owner_attested_m2_sha256 funding_weight_policy budget"
        )
        fields(data, required + (" symbols" if isinstance(data, dict) and "symbols" in data else ""),
               "INVALID_SCOPE_FIELDS")
        require(data["schema"] == SCHEMA and data["live_permitted"] is True, "LIVE_SCOPE_REQUIRED")
        require(data["stage"] in STAGES, "INVALID_STAGE")
        require(type(data["run_id"]) is str and RUN_ID.fullmatch(data["run_id"]), "INVALID_RUN_ID")
        since = bounded_int(data["not_before_ms"], 1, 2**63 - 1, "INVALID_SCOPE_TIME")
        expiry = bounded_int(data["expires_ms"], since + 1, min(2**63 - 1, since + DAY_MS), "INVALID_SCOPE_TTL")
        ca_sha = data["ca_bundle_sha256"]
        require(type(ca_sha) is str and SHA.fullmatch(ca_sha), "CA_PIN_REQUIRED")
        require(data["owner_attested_m2_sha256"] == M2_SHA256, "OWNER_ATTESTATION_PIN_REQUIRED")
        symbols = parse_symbols(data.get("symbols", SYMBOLS))
        result = cls(data["stage"], data["run_id"], since, expiry, TransportProfile.parse(data["transport_profile"]),
                     absolute_path(data["ca_bundle_path"]), ca_sha, FundingPolicy.parse(data["funding_weight_policy"]),
                     Budget.parse(data["budget"], symbols), hashlib.sha256(raw).hexdigest(), symbols)
        result.require_active(now)
        reject_environment(result.transport_profile)
        return result


def default_personal_config():
    proxy_requested = any(value for key, value in os.environ.items()
                          if key.upper() in {"HTTP_PROXY", "HTTPS_PROXY"})
    return {
        "transport_profile": {"mode": "EXPLICIT_LOCAL_PROXY" if proxy_requested else "DIRECT",
                              "proxy_uri": DEFAULT_PROXY if proxy_requested else None},
        "funding_weight_policy": {
            "provenance": "OWNER_EMPIRICAL_CONSERVATIVE_CAP",
            "assumed_debit_d": 5,
            "official_evidence_sha256": None,
            "owner_policy_note": "Personal conservative debit pending separately authorized S3 observation",
        },
        "budget": {"max_requests": 39, "max_weight": 240, "rolling_60s": {"requests": 39, "weight": 600},
                   "headroom_weight": 20},
    }


def load_personal_config(path):
    """Initialize a private config once, without replacing an existing operator file."""
    with open_directory(path.parent, outside_git=True) as directory:
        secure_dir_stat(os.fstat(directory))
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            temp = f".config-{secrets.token_hex(12)}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write((json.dumps(default_personal_config(), indent=2) + "\n").encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                os.unlink(temp, dir_fd=directory)
            os.fsync(directory)
        raw = protected_file(path)
    data = json_body(raw)
    required = "transport_profile funding_weight_policy budget"
    optional = " ".join(key for key in ("symbols", "event_bus", "advisory_v3", "event_advisory", "layer2", "owner_advisory", "client05_callback") if isinstance(data, dict) and key in data)
    fields(data, f"{required} {optional}".strip(), "INVALID_PERSONAL_CONFIG")
    return data, raw


def personal_scope(path, stage, now):
    require(stage in STAGES, "INVALID_STAGE")
    data, raw = load_personal_config(path)
    profile = TransportProfile.parse(data["transport_profile"])
    reject_environment(profile)
    symbols = parse_symbols(data.get("symbols", SYMBOLS))
    budget = Budget.parse(data["budget"], symbols)
    if stage == "S2_CANARY":
        budget = replace(budget, max_requests=2, max_weight=2)
    stamp = datetime.fromtimestamp(now // 1000, UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{stage.lower()}-{stamp}-{secrets.token_hex(12)}"
    scope_sha = hashlib.sha256(raw + b"\0" + run_id.encode()).hexdigest()
    return Scope(stage, run_id, now, now + DAY_MS, profile, None, SYSTEM_CA,
                 FundingPolicy.parse(data["funding_weight_policy"]), budget, scope_sha, symbols)


_CONFIRMATION_SEAL = object()


@dataclass(frozen=True)
class ForegroundConfirmation:
    scope: Scope
    _seal: object

    def check(self):
        require(self._seal is _CONFIRMATION_SEAL, "FOREGROUND_CONFIRMATION_REQUIRED")


def require_foreground():
    require(sys.stdin.isatty() and sys.stdout.isatty(), "FOREGROUND_TTY_REQUIRED")
    try:
        group = os.getpgrp()
        require(os.tcgetpgrp(sys.stdin.fileno()) == os.tcgetpgrp(sys.stdout.fileno()) == group,
                "FOREGROUND_TTY_REQUIRED")
    except OSError as exc:
        raise SourceBlocked("FOREGROUND_TTY_REQUIRED") from exc


def confirm_personal(scope: Scope, *, yes: bool) -> ForegroundConfirmation:
    if not yes:
        require_foreground()
        budget = scope.budget
        print(f"https://{HOST}:443 {scope.stage} via {scope.transport_profile.mode}. "
              f"Maximum {budget.max_requests} requests and {budget.max_weight} weight.", flush=True)
        print("Proceed? [y/N]: ", end="", flush=True)
        require(sys.stdin.readline(16).strip().lower() in {"y", "yes"}, "CONFIRMATION_DECLINED")
    scope.require_active(SystemClock().sample().wall_ms)
    return ForegroundConfirmation(scope, _CONFIRMATION_SEAL)


def confirm_foreground(scope: Scope) -> ForegroundConfirmation:
    require_foreground()
    scope.require_active(SystemClock().sample().wall_ms)
    token = secrets.token_hex(12)
    budget = scope.budget
    print(
        f"Venue https://{HOST}:443\nStage {scope.stage}\nTransport {scope.transport_profile.mode}"
        f"\nRun ID {scope.run_id}\nExpires UTC epoch ms {scope.expires_ms}\nScope SHA-256 {scope.sha256}"
        f"\nScan request cap {budget.max_requests}, weight cap {budget.max_weight}"
        f"\nRolling 60s request cap {budget.rolling_requests}, weight cap {budget.rolling_weight}"
        f"\nHeadroom margin {budget.headroom_weight}\nType this confirmation token {token}",
        flush=True,
    )
    answer = sys.stdin.readline(128)
    require(hmac.compare_digest(answer.encode(), (token + "\n").encode()), "CONFIRMATION_MISMATCH")
    scope.require_active(SystemClock().sample().wall_ms)
    return ForegroundConfirmation(scope, _CONFIRMATION_SEAL)
