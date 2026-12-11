"""Run one approved Market Structure Radar scan and deliver only its cards."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path


def load_sibling(name):
    """Load a peer script from the pinned deployment directory under Python -I."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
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
RECURRING_APPROVAL = APPROVAL.with_name("owner-recurrence-v2.json")
RELEASE_MANIFEST = APPROVAL.with_name("RELEASE_MANIFEST.json")
if os.environ.get("QUANT_RUNTIME_CONFIG"):
    from quant_runtime import RuntimePaths

    _paths = RuntimePaths.configured()
    if _paths.profile != "legacy":
        _release = Path(__file__).resolve().parent
        RELEASE_MANIFEST = _release / "RELEASE_MANIFEST.json"
        RECURRING_APPROVAL = _paths.policies / "releases" / _release.parent.name / RECURRING_APPROVAL.name
RADAR_SCRIPTS = ("run_radar", "radar_approval", "preflight_radar", "cadence_policy", "run_guardian", "bootstrap_daily_use")
_approval = load_sibling("radar_approval")
RECURRING_SCHEMA = _approval.RECURRING_SCHEMA
MAX_RECURRENCE = _approval.MAX_RECURRENCE
APPROVAL_SCHEMA = _approval.APPROVAL_SCHEMA
MAX_JSON_BYTES = _approval.MAX_JSON_BYTES
ALLOWED_CADENCES = _approval.ALLOWED_CADENCES
ApprovalError = _approval.ApprovalError
ApprovalRecord = _approval.ApprovalRecord
CADENCE_ONCALENDAR = _approval.CADENCE_ONCALENDAR
CADENCE_V2 = _approval.CADENCE_V2
CARD_ID = _approval.CARD_ID
CONFIG_KEYS = _approval.CONFIG_KEYS
DESTINATION_RE = _approval.DESTINATION_RE
EXPECTED_SERVICE_UNIT = _approval.EXPECTED_SERVICE_UNIT
FIELD_UNITS = _approval.FIELD_UNITS
FORBIDDEN_ENV_KEYS = _approval.FORBIDDEN_ENV_KEYS
FORBIDDEN_TIMER_DIRECTIVES = _approval.FORBIDDEN_TIMER_DIRECTIVES
FieldApproval = _approval.FieldApproval
INSTALLED_SYSTEMD_UNIT_DIRS = _approval.INSTALLED_SYSTEMD_UNIT_DIRS
ONCALENDAR_TO_CADENCE = _approval.ONCALENDAR_TO_CADENCE
OPTIONAL_APPROVAL_KEYS = _approval.OPTIONAL_APPROVAL_KEYS
OPTIONAL_CONFIG_KEYS = _approval.OPTIONAL_CONFIG_KEYS
RECURRING_CADENCES = _approval.RECURRING_CADENCES
RECURRING_KEYS = _approval.RECURRING_KEYS
REQUIRED_APPROVAL_KEYS = _approval.REQUIRED_APPROVAL_KEYS
SHA256_RE = _approval.SHA256_RE
SYSTEMD_TIMER_PROPERTIES = _approval.SYSTEMD_TIMER_PROPERTIES
TIMERS_CALENDAR_ENTRY_RE = _approval.TIMERS_CALENDAR_ENTRY_RE
_FORBIDDEN_TIMER_DIRECTIVES_LOWER = _approval._FORBIDDEN_TIMER_DIRECTIVES_LOWER
_SECRET_PREFIXES = _approval._SECRET_PREFIXES
_SECRET_SUBSTRINGS = _approval._SECRET_SUBSTRINGS
_check_timer_dropin_dirs = _approval._check_timer_dropin_dirs
_default_systemd_runner = _approval._default_systemd_runner
_open_parent_dir_nofollow = _approval._open_parent_dir_nofollow
_parse_strict_json = _approval._parse_strict_json
_parse_utc_iso8601 = _approval._parse_utc_iso8601
_read_regular_file_bytes = _approval._read_regular_file_bytes
check_environment = _approval.check_environment
is_installed_systemd_timer_path = _approval.is_installed_systemd_timer_path
resolve_timer_cadence = _approval.resolve_timer_cadence
should_verify_systemd_timer = _approval.should_verify_systemd_timer
valid_config_keys = _approval.valid_config_keys
verify_loaded_systemd_timer = _approval.verify_loaded_systemd_timer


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


def compute_config_sha256(config_path=None, *, expected_uid=None):
    return _approval.compute_config_sha256(CONFIG if config_path is None else config_path, expected_uid=expected_uid)


def validate_approval(*, approval_path=None, config_path=None, expected_uid=None, expected_cadence=None,
                      release_manifest_path=None, **kwargs):
    if approval_path is None:
        approval_path = RECURRING_APPROVAL if expected_cadence in RECURRING_CADENCES else APPROVAL
    uid = EXPECTED_APPROVAL_UID if expected_uid is None else expected_uid
    return _approval.validate_approval(
        approval_path=approval_path, config_path=CONFIG if config_path is None else config_path,
        config_uid=uid if config_path is not None else None, expected_uid=uid,
        expected_cadence=expected_cadence, release_manifest_path=release_manifest_path or RELEASE_MANIFEST,
        load_sibling=load_sibling, config_digest=compute_config_sha256,
        loaded_timer_verifier=verify_loaded_systemd_timer, **kwargs,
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
        return datetime.now(UTC) if now is None else now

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
    return _approval.verify_runtime_release(
        manifest_path, manifest_pin, expected_uid=EXPECTED_APPROVAL_UID,
        script_dir=Path(__file__).resolve().parent, radar_scripts=RADAR_SCRIPTS,
    )


def validate_field_approval(path, **kwargs):
    return _approval.validate_field_approval(path, load_sibling=load_sibling, **kwargs)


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


def _deliver_alerts(ledger, state_dir, selection, initial, approve, call):
    from quant_core.model import digest

    deliveries = []
    stopped = False
    destination = initial.approved_destination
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


def run_field(**kwargs):
    """Run one separately approved field scan."""
    return _run_v2(field=True, **kwargs)


def run_recurrence(*, timer_unit_path: Path, **kwargs):
    return _run_v2(timer_unit_path=timer_unit_path, **kwargs)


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
            with (
                suppress(OSError, ValueError, sqlite3.Error),
                read_store(state / 'market_evidence.sqlite') as db,
            ):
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
            from quant_transport.sqlite_util import RADAR_OPS_DOMAIN_DB

            RuntimeTelemetry(root / RADAR_OPS_DOMAIN_DB).record(CycleTelemetry(
                utc_timestamp(tick), (time.monotonic_ns() - started) // 1_000_000,
                metrics["requests"], metrics["weight"], metrics["mode"], metrics["breaker"],
                depth, oldest, calls, delivery_counts(result["delivery"]), mem_available_mib(),
            ))
        except (OSError, ValueError, sqlite3.Error):
            result["telemetry_error"] = "RUNTIME_TELEMETRY_WRITE_FAILED"



def _publish_advisory_manifest(state_dir, cards, universe, *, kind="NORMAL", reported_errors=None):
    """Expose a generation only after journal-bound collection has completed."""
    from quant_agent_bridge.publication_manifest import (
        PublicationManifestStore,
        canonical_expected_symbols,
        resolve_manifest_path,
    )

    try:
        store = PublicationManifestStore(resolve_manifest_path(state_dir))
        expected = canonical_expected_symbols(universe)
        if kind == "ACTIVE" and not reported_errors and len(cards) < len(expected):
            latest_ready = store.latest_ready()
            return {
                "status": "INCREMENTAL_RETAINED_READY" if latest_ready is not None else "INCREMENTAL_SKIPPED",
                "expected_symbols": list(expected),
                "active_symbols": [card["symbol"] for card in cards],
                "latest_ready_generation_id": latest_ready["generation_id"] if latest_ready is not None else None,
            }
        manifest = store.publish_cards(
            cards, expected_symbols=expected,
        )
        return {key: manifest[key] for key in ("generation_id", "status", "expected_symbols", "completed_symbols")}
    except (OSError, ValueError, KeyError, sqlite3.Error):
        return {"status": "PUBLICATION_INCOMPLETE"}


def _capture_scorecard_and_telemetry(root, state_dir, journal, cards, scan, source, tick, now_fn, result):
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
        return False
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
    return True


def _deliver_v2_outputs(
    result, *, state_dir, root, ledger, selection, initial, approve_delivery, call, unified_mode,
    now_fn, uid, tick, universe, events, advisory_policy, cards, field, summary, scan, source, reported_errors,
):
    from quant_agent_bridge._primitives import positive_timestamp, source_as_of
    from quant_agent_bridge.context_reader import read_card_context
    from quant_agent_bridge.feishu_environment import CARD_FORMAT
    from quant_core.admission import CausalAdapter
    from quant_core.model import DecisionError
    from quant_core.monitoring_contracts import utc_milliseconds

    if not unified_mode:
        result["delivery"] = _deliver_alerts(ledger, state_dir, selection, initial, approve_delivery, call)
        return

    by_card_id_events = {}
    for event in events:
        by_card_id_events.setdefault(event.source_card_id, event)
    if selection:
        sender = _radar_feishu_sender(
            state_dir,
            expected_config_sha256=initial.config_sha256,
            approved_destination=initial.approved_destination,
            expected_uid=uid,
        )
        result["unified_opportunity_delivery"] = []
        stopped = False
        for card, sel_events in selection:
            cid = card["card_id"]
            if stopped:
                result["unified_opportunity_delivery"].append({
                    "card_id": cid,
                    "render_mode": CARD_FORMAT,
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
                    "render_mode": CARD_FORMAT,
                    "status": "APPROVAL_CHANGED",
                    "delivery_status": "APPROVAL_CHANGED",
                })
                stopped = True
                continue
            reserved_state = {"attempt": None, "card_digest": None}
            try:
                ctx = read_card_context(root, card, card_lane="GENUINE", symbols=universe)
                matched_event = by_card_id_events.get(cid) if ctx["context"] is not None else None
                delivery_label = "AI_UNAVAILABLE" if advisory_policy.enabled else "AI_DISABLED"
                if matched_event is not None:
                    deadline_ms = utc_milliseconds(matched_event.tick_utc) + advisory_policy.max_event_age_seconds * 1000
                else:
                    as_of = source_as_of(card)
                    deadline_ms = (
                        as_of + 240_000
                        if positive_timestamp(as_of)
                        else tick + advisory_policy.max_event_age_seconds * 1000
                    )

                def reserve_before_send(delivery_key, events=sel_events, reservation=reserved_state):
                    if not events:
                        return True
                    attempt, _ = ledger.reserve_alert(
                        delivery_key.receive_id,
                        delivery_key.card_id,
                        delivery_key.card_digest,
                        events,
                    )
                    if attempt is None:
                        return False
                    reservation["attempt"] = attempt
                    reservation["card_digest"] = delivery_key.card_digest
                    return True

                sent = sender.send_unified_opportunity(
                    card=card,
                    market_context=ctx,
                    event=matched_event,
                    delivery_label=delivery_label,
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
                    "render_mode": CARD_FORMAT,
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
                            "render_mode": CARD_FORMAT,
                            "status": finish_state,
                            "delivery_status": "SENT" if finish_state == "SENT" else "NOT_SENT",
                        }
                ledger.finish_alert(reserved_state["attempt"], finish_state, CARD_FORMAT)
            result["unified_opportunity_delivery"].append(sent)
            if sent["status"] not in {"SENT", "ALREADY_SENT", "SKIPPED"}:
                stopped = True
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
                summary_view = build_market_summary_view(
                configured_symbols=universe,
                tick_ms=tick,
                now_ms=int(now_fn().timestamp() * 1000),
                cards=cards,
                contexts_by_symbol=contexts_by_symbol,
                symbol_errors=reported_errors,
                causal_4h_change_by_symbol=causal_4h_changes,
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
    from quant_agent_bridge.advisory_types import EventAdvisoryPolicy, advisory_config
    from quant_agent_bridge.candidate_events import (
        delivery_selection,
        plan_scan,
        scan_candidate_events,
    )
    from quant_core.cli import (
        private_state,
        s9_activation_present,
        s9_market_publication,
        scan_lock,
    )
    from quant_core.collector import GENUINE
    from quant_core.event_bus import EventBus, EventBusPolicy
    from quant_core.radar_runtime import active_symbols, radar_state_path
    from quant_core.radar_snapshot import prune_card_context
    from quant_core.reader import CoreJournalReader
    from quant_transport.budget import boot_id
    from quant_transport.clock import SystemClock
    from quant_transport.routes import SYMBOLS

    policy = load_sibling("cadence_policy")
    now_fn = clock if clock else lambda: now if now is not None else datetime.now(UTC)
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
    if s9_activation_present(state_dir):
        raise ApprovalError("S9_DEFAULT_OFF_DISABLED")
    root = private_state(radar_state_path(state_dir))

    with scan_lock(root), _cycle_telemetry(root, state_dir, tick, now_fn, result) as telemetry:
        if approve() != initial:
            raise ApprovalError("V2 dispatch binding changed")
        if s9_activation_present(state_dir):
            raise ApprovalError("S9_ACTIVATION_CHANGED")
        from quant_transport.sqlite_util import RADAR_OPS_DOMAIN_DB

        ledger = policy.TickLedger(root / RADAR_OPS_DOMAIN_DB)
        result["reconciled_delivery"] = _reconcile_alerts(ledger, state_dir, initial.approved_destination)
        journal = state_dir / "decision.sqlite"
        from quant_core.radar_journal import radar_reader_from_env

        fast_reader = radar_reader_from_env(state_dir) if not field else None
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
        telemetry.update(collecting=True, requests=None, weight=None)
        try:
            scan = call("quant", "scan", "--live", "--stage", STAGE, "--yes", "--radar-v2",
                        "--radar-tick-ms", str(tick), "--radar-config-sha256", initial.config_sha256,
                        *(("--radar-normal-minutes", str(normal_minutes)) if normal_minutes != 15 else ()))
        except (OSError, TypeError, ValueError, subprocess.CalledProcessError, ApprovalError):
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
        partial = kind == "ACTIVE" or bool(reported_errors)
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
        if not field and cards:
            result["advisory_publication"] = _publish_advisory_manifest(
                state_dir, cards, universe, kind=kind, reported_errors=reported_errors,
            )
        if reported_errors:
            result["symbol_errors"] = reported_errors
        if not _capture_scorecard_and_telemetry(root, state_dir, journal, cards, scan, source, tick, now_fn, result):
            return result | {"scan": "SCORECARD_CAPTURE_FAILED"}
        event_policy = EventBusPolicy.parse(config.get("event_bus", {}))
        advisory_policy = EventAdvisoryPolicy.parse(advisory_config(config))
        events = ()
        if event_policy.enabled:
            telemetry["bus_metrics"] = (None, None, None)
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
                bus = EventBus(root / RADAR_OPS_DOMAIN_DB, event_policy)
                telemetry["queue"] = bus
                result["candidate_events"] = bus.publish(events, now_ms=int(now_fn().timestamp() * 1000))
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                result["candidate_events_error"] = getattr(exc, "code", type(exc).__name__)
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
            if s9_activation_present(state_dir):
                raise ApprovalError("S9_ACTIVATION_CHANGED")
            return approve()

        _deliver_v2_outputs(
            result, state_dir=state_dir, root=root, ledger=ledger, selection=selection,
            initial=initial, approve_delivery=approve_delivery, call=call, unified_mode=unified_mode,
            now_fn=now_fn, uid=uid, tick=tick, universe=universe, events=events, advisory_policy=advisory_policy,
            cards=cards, field=field, summary=summary, scan=scan, source=source, reported_errors=reported_errors,
        )
        result["decision"] = ("SELECTED" if (selection or result.get("market_summary_delivery") or result.get("unified_opportunity_delivery")) else "SUPPRESSED_UNCHANGED" if plan["facts"]
                              else "SUPPRESSED_NO_QUALIFIED_DATA")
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
    return (bool(result.get("market_summary_error"))
            or any(entry["state"] in {"UNKNOWN_DELIVERY", "FAILED", "APPROVAL_CHANGED"}
                   for entry in result.get("delivery", []))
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
