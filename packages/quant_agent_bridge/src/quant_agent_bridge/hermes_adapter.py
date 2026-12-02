"""Typed, paired-sender boundary for native Hermes tools."""

from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_IMODE, S_ISREG
from time import monotonic, sleep

from quant_core.journal import MANUAL_ACTIONS

from .facade import AgentFacade, BridgeError, positive_timestamp, sha256_text

from .hermes_runs_client import HermesRunsClient, RunsError, make_advisory_request, normalized_telemetry


def native_advisory_backend(credentials_directory, provider):
    """Adapt the one native Runs host to the public-only EventAdvisoryV2 lane."""
    from .event_advisory import BackendReply, NativeHermesAdvisoryBackend

    client = HermesRunsClient(credentials_directory) if credentials_directory is not None else None

    def invoke(prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        if client is None or len(prompt) > max_input_tokens:
            raise RunsError("ADVISORY_NATIVE_HOST_UNAVAILABLE")
        deadline = monotonic() + timeout_ms / 1000
        run_deadline = deadline - min(0.25, timeout_ms / 4000)
        request = make_advisory_request(prompt, provider=provider, model=model_requested)
        run_id = client.start(request, deadline=run_deadline)
        terminal = False
        try:
            while monotonic() < run_deadline:
                status = client.status(run_id, deadline=run_deadline)
                state = status["status"]
                terminal = state in ("completed", "failed", "cancelled", "interrupted")
                if state == "completed":
                    telemetry = normalized_telemetry(status)
                    output = status.get("output")
                    if (type(output) is not str or telemetry["provider"] not in (None, provider)
                            or telemetry["model"] not in (None, model_requested)):
                        raise RunsError("ADVISORY_NATIVE_OUTPUT_UNCONFIRMED")
                    counters = telemetry["normalized"]
                    return BackendReply(output.encode("utf-8"), telemetry["model"],
                                        counters["input_tokens"], counters["output_tokens"])
                if terminal or state not in ("queued", "running"):
                    raise RunsError("ADVISORY_NATIVE_RUN_FAILED")
                sleep(max(0, min(0.05, run_deadline - monotonic())))
            raise TimeoutError("ADVISORY_NATIVE_DEADLINE")
        except RunsError:
            if monotonic() >= run_deadline:
                raise TimeoutError("ADVISORY_NATIVE_DEADLINE") from None
            raise
        finally:
            if not terminal and monotonic() < deadline:
                with suppress(RunsError):
                    client.stop(run_id, deadline=deadline)

    return NativeHermesAdvisoryBackend(invoke, public_only=True)


HOME_CHAT = "oc_76abb4b61114d408b94248bd4d9e646a"
OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]{1,64}")
MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_-]{1,100}")
POLICY_MAX_BYTES = 128 * 1024
FEEDBACK_FIELDS = {"sender_open_id", "chat_id", "card_id", "action", "time_ms", "note"}


@dataclass(frozen=True, slots=True)
class FeishuOrigin:
    """Constructed by the trusted gateway integration, independently of tool arguments."""

    sender_open_id: str
    chat_id: str
    message_id: str
    time_ms: int


def paired_senders(path: Path) -> set[str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                raise BridgeError("HERMES_POLICY_UNAVAILABLE")
            data = stream.read(POLICY_MAX_BYTES + 1)
        if len(data) > POLICY_MAX_BYTES:
            raise BridgeError("HERMES_POLICY_UNAVAILABLE")
        records = json.loads(data)
    except (OSError, UnicodeError, ValueError) as exc:
        raise BridgeError("HERMES_POLICY_UNAVAILABLE") from exc
    if not isinstance(records, dict) or any(not isinstance(record, dict) for record in records.values()):
        raise BridgeError("HERMES_POLICY_UNAVAILABLE")
    return {sender for sender in records if OPEN_ID.fullmatch(sender)}


def authorize(origin: FeishuOrigin, policy: Path) -> None:
    if (not isinstance(origin, FeishuOrigin) or origin.chat_id != HOME_CHAT
            or not isinstance(origin.sender_open_id, str) or not OPEN_ID.fullmatch(origin.sender_open_id)
            or not isinstance(origin.message_id, str) or not MESSAGE_ID.fullmatch(origin.message_id)
            or not positive_timestamp(origin.time_ms)):
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    if origin.sender_open_id not in paired_senders(policy):
        raise BridgeError("HERMES_SENDER_UNAUTHORIZED")


def record_feedback(facade: AgentFacade, origin: FeishuOrigin, payload: dict, policy: Path) -> dict:
    authorize(origin, policy)
    if not isinstance(payload, dict) or set(payload) != FEEDBACK_FIELDS:
        raise BridgeError("HERMES_FEEDBACK_INVALID")
    if (payload["sender_open_id"] != origin.sender_open_id or payload["chat_id"] != origin.chat_id
            or not positive_timestamp(payload["time_ms"]) or payload["time_ms"] != origin.time_ms):
        raise BridgeError("HERMES_ORIGIN_MISMATCH")
    if not sha256_text(payload["card_id"]):
        raise BridgeError("HERMES_FULL_CARD_ID_REQUIRED")
    if (not isinstance(payload["action"], str) or payload["action"] not in MANUAL_ACTIONS
            or not isinstance(payload["note"], str) or len(payload["note"]) > 2000):
        raise BridgeError("HERMES_FEEDBACK_INVALID")

    # Identify the person and the feedback event separately. The frozen journal deduplicates
    # by event identity, so two comments from the same verified sender can both be recorded.
    message_digest = sha256(origin.message_id.encode("ascii")).hexdigest()[:48]
    event = facade.record_manual_feedback(
        payload["card_id"], origin.sender_open_id, payload["action"], origin.time_ms, payload["note"],
        operator_event_id=f"{origin.sender_open_id}:{message_digest}",
    )
    return {**event, "card_id": payload["card_id"]}
