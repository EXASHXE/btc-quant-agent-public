"""Provision or refresh QUANT daily-use configs locally as root."""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import sys

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import cadence_policy
import run_radar
from quant_agent_bridge.event_advisory import FIXTURE_MODEL
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.feishu_sender import FeishuConfig
from quant_agent_bridge.hermes_adapter import OPEN_ID
from quant_agent_bridge.hermes_runs_client import CREDENTIAL_NAME
from quant_agent_bridge.unified_opportunity_view import RENDER_MODES
from quant_core.radar_runtime import radar_state_path
from quant_transport.http_entity import json_body
from quant_transport.layer2 import LIVE_APPROVAL_FILENAME, LIVE_APPROVAL_SCHEMA, LIVE_MODE, OPEN_ORDER_ROUTES, READ_ONLY_ROUTES
from quant_transport.routes import DAILY_USE_SYMBOLS, HOST, PORT, SYMBOLS, require, scan_request_limit
from quant_transport.scope import absolute_path, open_directory, protected_file
from quant_transport.transport_v3 import MAX_CA_BYTES, pinned_context

CONFIG_DIR = Path("/etc/quant-s6-radar")
STATE_DIR = radar_state_path(Path(run_radar.STATE))
DEFAULT_HERMES_NATIVE_PROVIDER = "gemini"
DEFAULT_HERMES_MODEL_REQUESTED = "gemini-4-hydrogen"
CERTIFICATE = re.compile(
    rb"^-----BEGIN CERTIFICATE-----\r?\n([A-Za-z0-9+/=\r\n]+)^-----END CERTIFICATE-----\r?$",
    re.MULTILINE,
)


def _json(data):
    return (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("ascii")


def _digest(raw):
    return None if raw is None else sha256(raw).hexdigest()


@contextmanager
def _private_directory(path, *, dry_run):
    with open_directory(path.parent, outside_git=True) as parent:
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if dry_run:
                yield None
                return
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        else:
            require(stat.S_ISDIR(info.st_mode), "BOOTSTRAP_DIRECTORY_PERMISSIONS")
        with open_directory(path, outside_git=True) as fd:
            info = os.fstat(fd)
            require(info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
                    "BOOTSTRAP_DIRECTORY_PERMISSIONS")
            yield fd


def _optional(path, **limits):
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return protected_file(path, root_owned=True, **limits)


def _existing(path):
    raw = _optional(path)
    if raw is None:
        return {}
    result = json_body(raw)
    require(type(result) is dict, "BOOTSTRAP_CONFIG_INVALID")
    return result


def _manifest(path):
    try:
        raw = run_radar._read_regular_file_bytes(
            path, label="Release manifest", check_owner_uid=0,
            forbid_group_world_write=True, max_bytes=1_048_576,
        )
    except FileNotFoundError:
        return None
    data = run_radar._parse_strict_json(raw, "Release manifest")
    require(data.get("schema") == "QUANT_S5_UNIFIED_RELEASE_V1", "BOOTSTRAP_RELEASE_MANIFEST_INVALID")
    return raw


def _ca_bundle(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with open_directory(path.parent) as parent, os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_CA_BYTES, "BOOTSTRAP_CA_SOURCE_INVALID")
        source = stream.read(MAX_CA_BYTES + 1)
        require(len(source) == info.st_size and os.fstat(stream.fileno()).st_ctime_ns == info.st_ctime_ns,
                "BOOTSTRAP_CA_SOURCE_INVALID")
    blocks = CERTIFICATE.findall(source)
    require(blocks and len(blocks) == source.count(b"-----BEGIN CERTIFICATE-----")
            == source.count(b"-----END CERTIFICATE-----"), "BOOTSTRAP_CA_SOURCE_INVALID")
    return b"".join(
        b"-----BEGIN CERTIFICATE-----\n" + b"\n".join(block.splitlines()) + b"\n-----END CERTIFICATE-----\n"
        for block in blocks
    )


def _publish(path, raw, directory, *, ca=False):
    name = ".bootstrap-" + secrets.token_hex(16)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if ca:
            pinned_context(path.with_name(name), _digest(raw), private_ca=True)
        os.replace(name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def _window(previous_start, previous_end, now, duration):
    if (previous_start is not None and previous_end is not None and previous_start.date() == now.date()
            and previous_start <= now < previous_end and previous_end - previous_start == duration):
        return previous_start, previous_end
    return now, now + duration


def _layer2_window(previous, now, duration):
    try:
        start, end = (datetime.fromtimestamp(previous[key] / 1000, timezone.utc)
                      for key in ("not_before_ms", "expires_ms"))
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        start = end = None
    return tuple(int(value.timestamp() * 1000) for value in _window(start, end, now, duration))


def _recurrence_window(previous, now, duration):
    try:
        start, end = (run_radar._parse_utc_iso8601(previous.get(key), key)
                      for key in ("valid_from_utc", "valid_until_utc"))
    except run_radar.ApprovalError:
        start = end = None
    return tuple(value.isoformat() for value in _window(start, end, now, duration))


def bootstrap(args, *, now):
    require(os.geteuid() == 0, "BOOTSTRAP_ROOT_REQUIRED")
    config_dir, state_dir, ca_source = map(absolute_path, (args.config_dir, args.state_dir, args.ca_source))
    operator = state_dir
    radar_suffix = "-radar-v2"
    if state_dir.name.endswith(radar_suffix) and state_dir.name != radar_suffix:
        operator = state_dir.with_name(state_dir.name.removesuffix(radar_suffix))
    if args.operator_state_dir is not None:
        operator = absolute_path(args.operator_state_dir)
    ca_path = config_dir / "certs" / f"static-layer2-ca-{now:%Y%m%d}.pem"
    credential = absolute_path(args.credential_path) if args.credential_path else None
    symbols = DAILY_USE_SYMBOLS if args.universe == "5sym" else SYMBOLS
    duration = timedelta(days=args.ttl_days)
    ca = _ca_bundle(ca_source)
    # Validate all inputs even when the destination directories do not exist yet.
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=ca.decode("ascii"))

    with ExitStack() as stack:
        directories = {}
        for path in dict.fromkeys((config_dir, operator, state_dir, ca_path.parent)):
            if args.dry_run and path.parent in directories and directories[path.parent] is None:
                directories[path] = None
            else:
                directories[path] = stack.enter_context(_private_directory(path, dry_run=args.dry_run))
            if path == config_dir and not args.dry_run:
                fcntl.flock(directories[path], fcntl.LOCK_EX)

        approval_path = config_dir / LIVE_APPROVAL_FILENAME
        guardian_path = config_dir / "owner-guardian.json"
        ingress_path = config_dir / "owner-feishu-ingress.json"
        recurrence_path = config_dir / "owner-recurrence-v2.json"
        market_path = operator / "config.json"
        manifest_path = config_dir / "RELEASE_MANIFEST.json"
        previous_layer2 = _existing(approval_path)
        previous_recurrence = _existing(recurrence_path)
        guardian = _existing(guardian_path)
        ingress = _existing(ingress_path)

        market = _existing(market_path)
        if market:
            require(run_radar.valid_config_keys(market), "BOOTSTRAP_MARKET_CONFIG_INVALID")
        else:
            market = json_body(Path(__file__).with_name("g2-market.example.json").read_bytes())
            market["funding_weight_policy"]["owner_policy_note"] = "Daily-use bootstrap conservative funding debit of 5."
        market["symbols"] = list(symbols)
        requests = scan_request_limit(symbols)
        market["budget"]["max_requests"] = requests
        rolling = market["budget"]["rolling_60s"]
        rolling["requests"] = max(rolling["requests"], requests)
        market["event_advisory"] = market.get("event_advisory", {"enabled": False}) | {"advisory_version": "v2"}
        if getattr(args, "advisory_render_mode", None) is not None:
            require(args.advisory_render_mode in RENDER_MODES, "BOOTSTRAP_ADVISORY_RENDER_MODE_INVALID")
            market["event_advisory"]["render_mode"] = args.advisory_render_mode
        requested_provider = getattr(args, "advisory_native_provider", None)
        requested_model = getattr(args, "advisory_model_requested", None)
        hermes_creds = getattr(args, "hermes_credentials_dir", None)
        if hermes_creds is not None:
            cred_dir = absolute_path(hermes_creds)
            with open_directory(cred_dir, outside_git=True) as cred_fd:
                dir_info = os.fstat(cred_fd)
                require(
                    dir_info.st_uid == 0 and stat.S_IMODE(dir_info.st_mode) in (0o500, 0o700),
                    "BOOTSTRAP_HERMES_CREDENTIAL_PERMISSIONS",
                )
                cred_info = os.stat(CREDENTIAL_NAME, dir_fd=cred_fd, follow_symlinks=False)
                require(
                    stat.S_ISREG(cred_info.st_mode)
                    and cred_info.st_uid == 0
                    and cred_info.st_nlink == 1
                    and stat.S_IMODE(cred_info.st_mode) in (0o400, 0o600)
                    and 16 <= cred_info.st_size <= 513,
                    "BOOTSTRAP_HERMES_CREDENTIAL_PERMISSIONS",
                )
        if hermes_creds is not None or requested_provider is not None:
            existing_adv = market["event_advisory"]
            native_provider = (
                requested_provider
                if requested_provider is not None
                else (existing_adv.get("native_provider") or DEFAULT_HERMES_NATIVE_PROVIDER)
            )
            existing_model = existing_adv.get("model_requested")
            if requested_model is not None:
                model_requested = requested_model
            elif isinstance(existing_model, str) and not existing_model.startswith("fixture"):
                model_requested = existing_model
            else:
                model_requested = DEFAULT_HERMES_MODEL_REQUESTED
            market["event_advisory"]["native_provider"] = native_provider
            market["event_advisory"]["model_requested"] = model_requested
        elif requested_model is not None:
            market["event_advisory"]["model_requested"] = requested_model
        try:
            parsed_advisory = EventAdvisoryPolicy.parse(market["event_advisory"])
        except ValueError:
            require(False, "BOOTSTRAP_EVENT_ADVISORY_INVALID")
        if parsed_advisory.native_provider is None and any(
            model not in (None, FIXTURE_MODEL)
            for model in (
                parsed_advisory.model_requested,
                parsed_advisory.fast_model_requested,
                parsed_advisory.strong_model_requested,
            )
        ):
            require(False, "BOOTSTRAP_EVENT_ADVISORY_INVALID")

        if args.owner_advisory_policy is not None:
            raw = run_radar._read_regular_file_bytes(
                absolute_path(args.owner_advisory_policy), label="Owner advisory policy",
                check_owner_uid=0, forbid_group_world_write=True, require_owner_only_mode=True,
            )
            market["owner_advisory"] = run_radar._parse_strict_json(raw, "Owner advisory policy")
        if "owner_advisory" in market:
            owner_policy, _ = run_radar.load_sibling("horizon_advisory").parse_owner_advisory(
                market["owner_advisory"], symbols,
            )
            if args.owner_advisory_policy and owner_policy.allow_unvalidated_personal_advisory and not owner_policy.revoked:
                market["event_bus"] = market.get("event_bus", {}) | {"enabled": True}
                market["event_advisory"]["enabled"] = True

        credential = credential or absolute_path(previous_layer2.get(
            "credential_path", str(config_dir / "credentials" / "layer2-read-only.json"),
        ))
        credential_pin = _digest(_optional(credential))
        layer2_active = credential_pin is not None and (
            args.approve_layer2 or previous_layer2.get("revoked") is False
        )
        require(not args.approve_layer2 or layer2_active, "BOOTSTRAP_CREDENTIAL_REQUIRED")
        started, expires = _layer2_window(previous_layer2, now, duration)
        approval = _json({
            "schema": LIVE_APPROVAL_SCHEMA, "mode": LIVE_MODE, "revoked": not layer2_active,
            "not_before_ms": started, "expires_ms": expires, "host": HOST, "port": PORT,
            "allowed_get_routes": previous_layer2.get("allowed_get_routes", sorted(READ_ONLY_ROUTES | OPEN_ORDER_ROUTES)),
            "profile": previous_layer2.get("profile", market["transport_profile"]),
            "ca_path": str(ca_path), "ca_sha256": _digest(ca),
            "credential_path": str(credential), "credential_sha256": credential_pin,
            "symbols": list(symbols), "cache_ttl_seconds": previous_layer2.get("cache_ttl_seconds", 90),
        })
        layer2 = {"enabled": layer2_active, "mode": LIVE_MODE, "approval_path": str(approval_path),
                  "approval_sha256": _digest(approval)}
        market["layer2"] = layer2
        market_raw = _json(market)

        feishu_path = operator / "feishu.json"
        feishu = _optional(feishu_path)
        release = _manifest(absolute_path(args.release_manifest) if args.release_manifest else manifest_path)
        require(not args.release_manifest or release is not None, "BOOTSTRAP_RELEASE_MANIFEST_REQUIRED")
        recurrence_active = release is not None and feishu is not None and (
            args.approve_recurrence or previous_recurrence.get("revoked") is False
        )
        require(not args.approve_recurrence or recurrence_active, "BOOTSTRAP_RECURRENCE_INPUTS_REQUIRED")
        destination = FeishuConfig.from_bytes(feishu).receive_id if feishu is not None else "UNCONFIGURED"
        if recurrence_active:
            previous_destination = previous_recurrence.get("approved_destination")
            require(args.approve_recurrence or destination == previous_destination,
                    "BOOTSTRAP_DESTINATION_REAPPROVAL_REQUIRED")
            require(run_radar.DESTINATION_RE.fullmatch(destination)
                    and not destination.lower().startswith(run_radar._SECRET_PREFIXES)
                    and not any(word in destination.lower() for word in run_radar._SECRET_SUBSTRINGS),
                    "BOOTSTRAP_DESTINATION_INVALID")
        valid_from, valid_until = _recurrence_window(previous_recurrence, now, duration)
        cadence = previous_recurrence.get("cadence", run_radar.CADENCE_V2)
        normal, active = run_radar.RECURRING_CADENCES[cadence]
        recurrence = _json({
            "schema": run_radar.RECURRING_SCHEMA, "revoked": not recurrence_active,
            "valid_from_utc": valid_from, "valid_until_utc": valid_until, "cadence": cadence,
            "policy": cadence_policy.POLICY if cadence == run_radar.CADENCE_V2 else "S6_UTC_GRID_CONFIGURED_FULL_PLAN_V1",
            "normal_minutes": normal, "active_minutes": active, "summary_hours": 4,
            "daily_limits": previous_recurrence.get(
                "daily_limits", dict(zip(("cycles", "requests", "weight"), cadence_policy.DAILY_MAX, strict=True)),
            ),
            "approved_destination": destination, "feishu_config_sha256": _digest(feishu),
            "config_sha256": _digest(market_raw), "release_manifest_sha256": _digest(release),
        })

        guardian_feishu_path = absolute_path(guardian.get("feishu_config_path", str(config_dir / "guardian-feishu.json")))
        guardian_feishu = _optional(guardian_feishu_path)
        guardian_destination = FeishuConfig.from_bytes(guardian_feishu).receive_id if guardian_feishu else "UNCONFIGURED"
        guardian_ready = layer2_active and guardian_feishu is not None
        require(not args.enable_guardian or guardian_ready, "BOOTSTRAP_GUARDIAN_INPUTS_REQUIRED")
        guardian_enabled = guardian_ready and (args.enable_guardian or guardian.get("enabled") is True)
        if guardian_enabled:
            require(args.enable_guardian or guardian.get("receive_id") == guardian_destination,
                    "BOOTSTRAP_GUARDIAN_DESTINATION_REAPPROVAL_REQUIRED")
        guardian = _json({
            "enabled": guardian_enabled, "state": str(state_dir), "layer2": layer2,
            "feishu_config_path": str(guardian_feishu_path), "feishu_config_sha256": _digest(guardian_feishu),
            "receive_id": guardian_destination,
        })

        ingress_enabled = args.enable_ingress or ingress.get("enabled") is True
        recipient = args.recipient_open_id or ingress.get("recipient_open_id", "UNCONFIGURED")
        if ingress_enabled:
            require(OPEN_ID.fullmatch(recipient) and (args.enable_ingress or recipient == ingress.get("recipient_open_id")),
                    "BOOTSTRAP_INGRESS_RECIPIENT_APPROVAL_REQUIRED")
        ingress = _json({
            "enabled": ingress_enabled, "state": str(operator), "radar_state": str(state_dir), "layer2": layer2,
            "port": ingress.get("port", 8643), "recipient_open_id": recipient,
            "pairing_policy": ingress.get("pairing_policy", str(config_dir / "owner-paired-senders.json")),
            "tls_certificate": ingress.get("tls_certificate", str(config_dir / "feishu-gateway-tls.pem")),
        })

        outputs = {ca_path: ca, approval_path: approval, market_path: market_raw,
                   guardian_path: guardian, ingress_path: ingress, recurrence_path: recurrence}
        if args.release_manifest:
            outputs = {manifest_path: release, **outputs}
        existing = {
            path: _manifest(path) if path == manifest_path else _optional(path, max_bytes=MAX_CA_BYTES)
            for path in outputs
        }
        if manifest_path in existing and existing[manifest_path] is not None:
            info = manifest_path.lstat()
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_gid != 0:
                existing[manifest_path] = None
        if not args.dry_run:
            for path, raw in outputs.items():
                if existing[path] != raw:
                    _publish(path, raw, directories[path.parent], ca=path == ca_path)
        return {
            str(Path("<state-dir>" if path == market_path else "<config-dir>") /
                (path.name if path != ca_path else Path("certs") / path.name)):
            {"permissions": "0600 root:root nlink=1" if not args.dry_run else "planned 0600 root:root nlink=1",
             "sha256": _digest(raw)}
            for path, raw in outputs.items()
        }


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("--config-dir", default=str(CONFIG_DIR))
    parser.add_argument("--state-dir", default=str(STATE_DIR), help="private Radar and Guardian state directory")
    parser.add_argument("--operator-state-dir", help="operator directory containing config.json and feishu.json")
    parser.add_argument("--ca-source", default="/etc/ssl/certs/ca-certificates.crt")
    parser.add_argument("--universe", choices=("5sym", "3sym"), default="5sym")
    parser.add_argument("--ttl-days", type=int, default=365, metavar="1..365")
    parser.add_argument("--credential-path")
    parser.add_argument("--release-manifest", help="install and pin the verified release manifest")
    parser.add_argument("--owner-advisory-policy", help="install a private local v1.3 Owner advisory policy JSON")
    parser.add_argument(
        "--advisory-render-mode",
        choices=RENDER_MODES,
        default=None,
        help="opt-in event advisory card render mode (default preserves DUAL_CARD)",
    )
    parser.add_argument(
        "--hermes-credentials-dir",
        help="validate root-only permissions of local Hermes Runs credential directory without reading secrets",
    )
    parser.add_argument(
        "--advisory-native-provider",
        default=None,
        help="native Hermes provider for event_advisory (defaults to gemini when --hermes-credentials-dir is set)",
    )
    parser.add_argument(
        "--advisory-model-requested",
        default=None,
        help="model_requested for native event_advisory (defaults to gemini-4-hydrogen when native Hermes is configured)",
    )
    parser.add_argument("--approve-layer2", action="store_true", help="grant read-only capture with a local credential")
    parser.add_argument("--approve-recurrence", action="store_true", help="approve the configured Feishu destination")
    parser.add_argument("--enable-guardian", action="store_true", help="approve the configured Guardian destination")
    parser.add_argument("--enable-ingress", action="store_true", help="approve the configured ingress recipient")
    parser.add_argument("--recipient-open-id")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.ttl_days <= 365:
        parser.error("--ttl-days must be between 1 and 365")
    now = datetime.now(timezone.utc)
    now = now.replace(microsecond=now.microsecond // 1000 * 1000)
    try:
        summary = bootstrap(args, now=now)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"error": getattr(exc, "code", "BOOTSTRAP_INVALID_OR_UNAVAILABLE")}))
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
