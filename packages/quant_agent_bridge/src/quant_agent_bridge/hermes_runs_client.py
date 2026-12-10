"""Bounded client for the source-pinned Hermes native Runs protocol."""

import http.client
import math
import os
import re
import socket
import stat
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import Timer
from time import monotonic, sleep

from quant_core.model import encode
from quant_transport.http_entity import json_body

HOST = "127.0.0.1"
PORT = 8642
DECLARED_SESSION = "quant:proactive:v1"
ADVISORY_SESSION = "quant:event-advisory:v2"
MARKET_REVIEW_SESSION = "quant:market-review:v1"
SOURCE_REVISION = "2e0157dd930767521e3f9ed1a7f61a7b59a0576d"
HERMES_RUNS_CONTRACT_V1 = {
    "schema": "QUANT_HERMES_RUNS_CLIENT_CONTRACT_V1",
    "host": HOST,
    "proposed_port": PORT,
    "session_key": ADVISORY_SESSION,
    "credential_name": "quant-hermes-runs",
    "source_revision": SOURCE_REVISION,
    "routes": ("POST /v1/runs", "GET /v1/runs/{run_id}",
               "GET /v1/runs/{run_id}/events", "POST /v1/runs/{run_id}/stop"),
    "per_request_tool_disable": "NOT_SUPPORTED_BY_SOURCE",
    "live_socket_verification": "NOT_VERIFIED",
    "live_model_calls_authorized": False,
}
CREDENTIAL_NAME = "quant-hermes-runs"
FEISHU_CREDENTIAL_NAME = "quant-feishu-analysis"
FEISHU_GATEWAY_KEY = "quant-feishu-gateway-key"
FEISHU_ACTION_KEY = "quant-feishu-action-key"
RUN_ID = re.compile(r"run_[0-9a-f]{32}")
ADVISORY_V3_SESSION = re.compile(r"quant:advisory:v3:[0-9a-f]{64}")
IDENTITY = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
SHA = re.compile(r"[0-9a-f]{64}")
CREDENTIAL = re.compile(rb"[A-Za-z0-9_.~+/=-]{16,512}")
MAX_WIRE_BYTES = 65_536
MAX_EVENTS_WIRE_BYTES = 1_048_576
AUXILIARY_ACCOUNTING_WAIT_S = 1.0
MUTATION_TIMEOUT_S = 3.0
STATUS_TIMEOUT_S = 6.0
POLL_INTERVAL_S = 0.5
MAX_POLL_BACKOFF_S = 2.0
RETRYABLE_STATUS_HTTP = frozenset({408, 429, 500, 502, 503, 504})
STATES = frozenset({"queued", "running", "waiting_for_approval", "stopping", "completed", "failed",
                    "cancelled", "interrupted", "unknown"})
TERMINAL = frozenset({"completed", "failed", "cancelled"})
ADVISORY_TERMINAL = TERMINAL | {"interrupted"}
ADVISORY_V2_INSTRUCTIONS = (
    "Return only the EventAdvisoryV2 JSON requested in the input. Use the supplied public observations "
    "only. Do not call tools, access memory, or retrieve other context."
)
MARKET_REVIEW_INSTRUCTIONS = "Return only the QUANT market-review response JSON. Use only supplied market facts."

STATIC_INSTRUCTIONS = (
    "Interpret the supplied immutable QUANT observations. Return only JSON with thesis, risks, "
    "invalidation and missingness from the approved vocabulary. Do not call tools, access memory, "
    "or invent facts, prices, fills, balances, predictions or eligibility."
)
DISPATCH_BLOCKERS = (
    "PROACTIVE_PRINCIPAL_BINDING_UNVERIFIED",
    "PROACTIVE_MEMORY_ISOLATION_UNVERIFIED",
    "UPSTREAM_HARD_BUDGET_UNENFORCEABLE",
)


class RunsError(ValueError):
    """A bounded protocol error. Carries no raw response or credential."""

    def __init__(self, code, *, metrics=None):
        super().__init__(code)
        self.code = code
        self.metrics = dict(metrics or {})


class RetryableStatusError(RunsError):
    """A transient read-only status failure. The admitted run may still be healthy."""


def scoped_credential(directory: Path, name):
    limits = {CREDENTIAL_NAME: 513, FEISHU_CREDENTIAL_NAME: 16_384,
              FEISHU_GATEWAY_KEY: 512, FEISHU_ACTION_KEY: 512}
    if name not in limits:
        raise RunsError("CREDENTIAL_NAME_UNAPPROVED")
    maximum = limits[name]
    directory = Path(directory)
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise RunsError("RUNS_CREDENTIAL_DIRECTORY")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        parent = os.fstat(fd)
        if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) not in {0o500, 0o700}:
            raise RunsError("RUNS_CREDENTIAL_DIRECTORY")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) not in {0o400, 0o600} or not 1 <= info.st_size <= maximum):
                raise RunsError("RUNS_CREDENTIAL_FILE")
            raw = stream.read(maximum + 1)
            if len(raw) != info.st_size or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
                raise RunsError("RUNS_CREDENTIAL_FILE")
    finally:
        os.close(fd)
    return raw


def private_credential(directory: Path):
    token = scoped_credential(directory, CREDENTIAL_NAME).removesuffix(b"\n")
    if not CREDENTIAL.fullmatch(token):
        raise RunsError("RUNS_CREDENTIAL_FORMAT")
    return token.decode("ascii")


@dataclass(frozen=True)
class RunRequest:
    key: str
    fingerprint: str
    body: bytes = field(repr=False)
    session_key: str = DECLARED_SESSION


def make_request(*, observation, vocabulary, provider, model, request_scope):
    if not all(isinstance(value, str) and IDENTITY.fullmatch(value) for value in (provider, model)):
        raise RunsError("RUNS_REQUEST_MODEL")
    body = {"provider": provider, "model": model, "instructions": STATIC_INSTRUCTIONS,
            "input": encode({"observation": observation, "vocabulary": vocabulary})}
    return _run_request(body, request_scope, DECLARED_SESSION)


def make_advisory_request(prompt, *, provider, model):
    if not all(isinstance(value, str) and IDENTITY.fullmatch(value) for value in (provider, model)):
        raise RunsError("RUNS_REQUEST_MODEL")
    if type(prompt) is not bytes or not prompt:
        raise RunsError("RUNS_REQUEST_INPUT")
    body = {
        "provider": provider, "model": model,
        "instructions": ADVISORY_V2_INSTRUCTIONS,
        "input": prompt.decode("utf-8"),
    }
    return _run_request(body, "event-advisory-v2", ADVISORY_SESSION)


def make_tiered_advisory_request(prompt, *, provider, model, routing_tier):
    """Build a bounded EventAdvisoryV2 Runs request; ZERO tier is strictly forbidden."""
    if routing_tier == "ZERO":
        raise RunsError("RUNS_TIER_ZERO_FORBIDDEN")
    if routing_tier not in ("FAST", "STRONG"):
        raise RunsError("RUNS_TIER_INVALID")
    return make_advisory_request(prompt, provider=provider, model=model)


def _run_request(body, request_scope, session_key):
    raw = encode(body).encode()
    if len(raw) > 32_768:
        raise RunsError("RUNS_REQUEST_SIZE")
    fingerprint = sha256(encode({"body": body, "gateway_session_key": session_key}).encode()).hexdigest()
    key = "quant-v1-" + sha256(encode([request_scope, fingerprint]).encode()).hexdigest()
    return RunRequest(key, fingerprint, raw, session_key)


def _id(value):
    return value if isinstance(value, str) and IDENTITY.fullmatch(value) else None


def normalized_telemetry(status):
    """Preserve only recognized counters, with no inference from missing or normalized values."""
    usage = status.get("usage")
    usage = usage if type(usage) is dict else {}
    counters = {
        name: value if type(value := usage.get(name)) is int and 0 <= value < 2**63 else None
        for name in ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens")
    }
    runtime = status.get("runtime")
    runtime = runtime if type(runtime) is dict else {}
    return {
        "declared_session_key": DECLARED_SESSION, "physical_session_id": _id(status.get("session_id")),
        "provider": _id(runtime.get("provider")), "model": _id(runtime.get("model")),
        "route_source": _id(runtime.get("route_source")), "native_profile": None,
        "usage_provenance": "HERMES_NORMALIZED_SESSION_COUNTERS" if usage else "UNKNOWN",
        "normalized": counters, "raw_usage": None, "reasoning_tokens": None, "latency_ms": None,
        "physical_attempt_ids": None, "main_requests": None, "retry_requests": None, "auxiliary_requests": None,
        "cache_billing_benefit": None,
    }


class HermesRunsClient:
    """Fixed loopback endpoint for the approved native Hermes host."""

    def __init__(self, credentials_directory, *, port: int | None = None):
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise RunsError("RUNS_PORT_INVALID")
        self._directory = Path(credentials_directory)
        self._port = port

    @property
    def port(self) -> int:
        resolved = PORT if self._port is None else self._port
        if type(resolved) is not int or not 1 <= resolved <= 65535:
            raise RunsError("RUNS_PORT_INVALID")
        return resolved

    def __repr__(self) -> str:
        return f"HermesRunsClient(host={HOST!r}, port={self.port})"

    def _wire(self, method, path, *, body=None, request=None, deadline):
        if deadline <= monotonic():
            raise RunsError("RUNS_WIRE_DEADLINE")
        status_read = method == "GET"
        try:
            token = private_credential(self._directory)
        except OSError:
            raise RunsError("RUNS_EFFECT_UNCONFIRMED") from None
        started = monotonic()
        wire_deadline = min(deadline, started + STATUS_TIMEOUT_S) if status_read else deadline
        left = wire_deadline - started
        if left <= 0:
            raise RunsError("RUNS_WIRE_DEADLINE")
        socket_timeout = left if status_read else min(MUTATION_TIMEOUT_S, left)
        connection = http.client.HTTPConnection(HOST, self.port, timeout=socket_timeout)
        timer = None
        try:
            headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            if request is not None:
                headers.update({"Idempotency-Key": request.key, "X-Hermes-Session-Key": request.session_key})
            connection.connect()
            remaining = wire_deadline - monotonic()
            if remaining <= 0:
                if status_read:
                    raise RetryableStatusError("RUNS_STATUS_TIMEOUT")
                raise RunsError("RUNS_WIRE_DEADLINE")
            transport_socket = connection.sock

            def end_exchange():
                with suppress(OSError):
                    transport_socket.shutdown(socket.SHUT_RDWR)

            timer = Timer(remaining, end_exchange)
            timer.daemon = True
            timer.start()
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as reply:
                if reply.status != (202 if request is not None else 200):
                    if status_read and reply.status in RETRYABLE_STATUS_HTTP:
                        raise RetryableStatusError("RUNS_STATUS_HTTP_TRANSIENT")
                    raise RunsError("RUNS_HTTP_UNCONFIRMED")
                echoed_session = reply.getheader("X-Hermes-Session-Key")
                replay_header = reply.getheader("Idempotency-Replayed")
                raw = reply.read(MAX_WIRE_BYTES + 1)
            if status_read and monotonic() >= wire_deadline:
                raise RetryableStatusError("RUNS_STATUS_TIMEOUT")
            if monotonic() >= deadline or len(raw) > MAX_WIRE_BYTES:
                raise RunsError("RUNS_REPLY_BOUNDED")
            record = json_body(raw)
            if type(record) is not dict:
                raise RunsError("RUNS_REPLY_INVALID")
            return record, echoed_session, replay_header
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if isinstance(exc, RunsError):
                raise
            if status_read:
                if isinstance(exc, (OSError, http.client.HTTPException)):
                    raise RetryableStatusError("RUNS_STATUS_TRANSPORT_TRANSIENT") from None
                raise RunsError("RUNS_STATUS_UNCONFIRMED") from None
            raise RunsError("RUNS_EFFECT_UNCONFIRMED") from None
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()

    def events(self, run_id, *, deadline):
        """Read the terminal run's retained SSE history; no model or provider action."""
        path = self._run_path(run_id) + "/events"
        if deadline <= monotonic():
            raise RunsError("RUNS_EVENTS_DEADLINE")
        try:
            token = private_credential(self._directory)
        except OSError:
            raise RunsError("RUNS_EVENTS_UNATTESTED") from None
        wire_deadline = min(deadline, monotonic() + STATUS_TIMEOUT_S)
        left = wire_deadline - monotonic()
        if left <= 0:
            raise RunsError("RUNS_EVENTS_DEADLINE")
        connection = http.client.HTTPConnection(HOST, self.port, timeout=left)
        timer = None
        try:
            connection.connect()
            transport_socket = connection.sock

            def end_exchange():
                with suppress(OSError):
                    transport_socket.shutdown(socket.SHUT_RDWR)

            timer = Timer(left, end_exchange)
            timer.daemon = True
            timer.start()
            connection.request("GET", path, headers={
                "Authorization": "Bearer " + token,
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
            })
            with connection.getresponse() as response:
                content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
                if response.status != 200 or content_type != "text/event-stream":
                    raise RunsError("RUNS_EVENTS_UNATTESTED")
                raw = response.read(MAX_EVENTS_WIRE_BYTES + 1)
            if monotonic() >= wire_deadline or len(raw) > MAX_EVENTS_WIRE_BYTES:
                raise RunsError("RUNS_EVENTS_UNATTESTED")
            try:
                text = raw.decode("utf-8").replace("\r\n", "\n")
            except UnicodeDecodeError:
                raise RunsError("RUNS_EVENTS_UNATTESTED") from None
            events = []
            for frame in text.split("\n\n"):
                data = "\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:"))
                if not data or data == "[DONE]":
                    continue
                record = json_body(data.encode("utf-8"))
                if type(record) is not dict:
                    raise RunsError("RUNS_EVENTS_UNATTESTED")
                events.append(record)
            if not events:
                raise RunsError("RUNS_EVENTS_UNATTESTED")
            return events, sha256(raw).hexdigest()
        except RunsError:
            raise
        except (OSError, http.client.HTTPException, ValueError):
            raise RunsError("RUNS_EVENTS_UNATTESTED") from None
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()

    def start(self, request, *, deadline):
        body = json_body(request.body)
        claimed = sha256(encode({"body": body, "gateway_session_key": request.session_key}).encode()).hexdigest()
        if (request.session_key not in (DECLARED_SESSION, ADVISORY_SESSION, MARKET_REVIEW_SESSION)
                and ADVISORY_V3_SESSION.fullmatch(request.session_key) is None):
            raise RunsError("RUNS_INTENT_MISMATCH")
        if (claimed != request.fingerprint or not re.fullmatch(r"quant-v1-[a-f0-9]{64}", request.key)):
            raise RunsError("RUNS_INTENT_MISMATCH")
        record, echoed, replay = self._wire("POST", "/v1/runs", body=request.body, request=request, deadline=deadline)
        run_id, state = record.get("run_id"), record.get("status")
        replayed = record.get("replayed")
        if (echoed != request.session_key or not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id)
                or type(replayed) is not bool or (replay == "true") != replayed or replay not in (None, "true")
                or (state not in STATES if replayed else state != "started")):
            raise RunsError("RUNS_ADMISSION_UNCONFIRMED")
        return run_id

    def status(self, run_id, *, deadline):
        record, _, _ = self._wire("GET", self._run_path(run_id), deadline=deadline)
        if record.get("run_id") != run_id or record.get("object") != "hermes.run" or record.get("status") not in STATES:
            raise RunsError("RUNS_STATUS_UNCONFIRMED")
        return record

    def stop(self, run_id, *, deadline):
        record, _, _ = self._wire("POST", self._run_path(run_id) + "/stop", body=b"{}", deadline=deadline)
        if record.get("run_id") != run_id:
            raise RunsError("RUNS_STOP_UNCONFIRMED")
        # A separate GET is required to establish a terminal outcome.
        return "STOP_REQUESTED"

    @staticmethod
    def _run_path(run_id):
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise RunsError("RUNS_RUN_ID")
        return "/v1/runs/" + run_id


def _poll_advisory_status(client, run_id, *, deadline, poll_interval_s):
    backoff = poll_interval_s
    while monotonic() < deadline:
        try:
            status = client.status(run_id, deadline=deadline)
        except RetryableStatusError:
            delay = backoff
            backoff = min(MAX_POLL_BACKOFF_S, backoff * 2)
        except RunsError:
            if monotonic() >= deadline:
                raise TimeoutError("ADVISORY_NATIVE_DEADLINE") from None
            raise
        else:
            state = status["status"]
            if state in ADVISORY_TERMINAL:
                return status
            if state == "waiting_for_approval":
                raise RunsError("ADVISORY_NATIVE_APPROVAL_BLOCKED")
            if state not in ("queued", "running"):
                raise RunsError("ADVISORY_NATIVE_RUN_FAILED")
            delay = backoff = poll_interval_s
        sleep(max(0.0, min(delay, deadline - monotonic())))
    raise TimeoutError("ADVISORY_NATIVE_DEADLINE")


def _run_timestamp(value):
    if type(value) not in (int, float, Decimal):
        return None
    normalized = float(value)
    return normalized if math.isfinite(normalized) and normalized > 0 else None


def _run_completion_timestamp(status, events, run_id):
    """Normalize the poll timestamp or attest the terminal SSE timestamp."""
    raw = status.get("updated_at")
    if raw is None:
        if status.get("status") != "completed" or not isinstance(events, list) or not events:
            return None
        terminal = events[-1]
        if (type(terminal) is not dict or terminal.get("event") != "run.completed"
                or terminal.get("run_id") != run_id):
            return None
        raw = terminal.get("timestamp")
    return _run_timestamp(raw)


def run_advisory_request(client, request, *, provider, model_requested, timeout_ms,
                         poll_interval_s=POLL_INTERVAL_S, skill_sha256=None,
                         state_db_path="/root/.hermes/state.db", require_execution_evidence=True):
    """Admit once; verify runtime identity, retained run events and read-only state.db evidence."""
    from .advisory_types import BackendReply
    from .advisory_v3 import measure_visible_output
    from .hermes_state_evidence import HermesStateDBEvidenceReader, HermesStateEvidenceError

    if type(timeout_ms) is not int or timeout_ms <= 0:
        raise RunsError("RUNS_WIRE_DEADLINE")
    deadline = monotonic() + timeout_ms / 1000
    cleanup_s = min(0.25, timeout_ms / 4000)
    run_deadline = deadline - cleanup_s
    run_id = client.start(request, deadline=run_deadline)
    try:
        status = _poll_advisory_status(client, run_id, deadline=run_deadline, poll_interval_s=poll_interval_s)
    except (RunsError, TimeoutError) as error:
        recovery_deadline = min(deadline - cleanup_s / 2, monotonic() + cleanup_s / 2)
        status = None
        if monotonic() < recovery_deadline:
            with suppress(RunsError):
                status = client.status(run_id, deadline=recovery_deadline)
        if status is None or status["status"] not in ADVISORY_TERMINAL:
            if monotonic() < deadline:
                with suppress(RunsError):
                    client.stop(run_id, deadline=deadline)
            raise
        if not isinstance(error, TimeoutError):
            raise

    if status["status"] != "completed":
        raise RunsError("ADVISORY_NATIVE_RUN_FAILED")
    output = status.get("output")
    if type(output) is not str:
        raise RunsError("ADVISORY_NATIVE_OUTPUT_UNCONFIRMED")
    telemetry = normalized_telemetry(status)
    if not require_execution_evidence:
        # Legacy V2/market-review contracts predate the V3 evidence gate.
        # Preserve their existing wire semantics, with explicit session counter scopes.
        from .advisory_types import PROVIDER_USAGE_MINIMUMS
        if (telemetry["provider"] not in (None, provider)
                or telemetry["model"] not in (None, model_requested)):
            raise RunsError("ADVISORY_NATIVE_OUTPUT_UNCONFIRMED")
        usage = status.get("usage")
        counters = {field: usage.get(field) for field in PROVIDER_USAGE_MINIMUMS} if type(usage) is dict else {}
        return BackendReply(output.encode("utf-8"), telemetry["model"],
                            input_tokens_scope="HERMES_SESSION", output_tokens_scope="HERMES_SESSION",
                            **counters)
    session_id = telemetry["physical_session_id"]
    events = None
    events_sha256 = None
    run_created_at = _run_timestamp(status.get("created_at"))
    run_updated_at = _run_timestamp(status.get("updated_at"))
    runtime_provider = telemetry["provider"]
    runtime_model = telemetry["model"]
    reader = HermesStateDBEvidenceReader(state_db_path)
    runtime = status.get("runtime")
    if (runtime is not None and type(runtime) is not dict) or (
        type(runtime) is dict and any(runtime.get(key) not in (None, "") and _id(runtime[key]) is None
                                      for key in ("provider", "model"))
    ):
        raise RunsError("PROVIDER_MODEL_UNATTESTED", metrics={
            "run_id": run_id, "physical_session_id": session_id,
            "provider_requested": provider, "model_requested": model_requested,
            "identity_verified": False, "identity_verification_reason": "RUNTIME_IDENTITY_INVALID",
            "isolation_verified": False, "run_status": "completed",
        })
    try:
        events, events_sha256 = client.events(run_id, deadline=deadline)
        run_updated_at = _run_completion_timestamp(status, events, run_id)
        evidence = reader.verify_execution(
            run_id=run_id,
            session_id=session_id,
            run_created_at=run_created_at,
            run_updated_at=run_updated_at,
            runtime_provider=runtime_provider,
            runtime_model=runtime_model,
            events=events,
        )
        # Hermes title upgrades are best-effort background work. Wait briefly
        # only when the session says an LLM title exists but its usage row has
        # not landed yet; derived/unavailable titles never block main inference.
        auxiliary_deadline = min(deadline, monotonic() + AUXILIARY_ACCOUNTING_WAIT_S)
        while (evidence["auxiliary_accounting_status"] == "PENDING_AT_OBSERVATION"
               and monotonic() < auxiliary_deadline):
            sleep(min(0.1, max(0.0, auxiliary_deadline - monotonic())))
            evidence = reader.verify_execution(
                run_id=run_id,
                session_id=session_id,
                run_created_at=run_created_at,
                run_updated_at=run_updated_at,
                runtime_provider=runtime_provider,
                runtime_model=runtime_model,
                events=events,
            )
    except HermesStateEvidenceError as error:
        identity_verified = error.metrics.get("identity_verified", False) is True
        identity_reason = error.metrics.get("identity_verification_reason")
        if not identity_verified:
            identity_reason = error.reason
        detail = error.metrics | {
            "run_id": run_id,
            "physical_session_id": session_id,
            "provider_requested": provider,
            "model_requested": model_requested,
            "execution_provenance": "HERMES_RUNS_AND_STATE_DB",
            "identity_verified": identity_verified,
            "identity_verification_reason": identity_reason,
            "isolation_verified": error.metrics.get("isolation_verified", False),
            "isolation_verification_reason": error.reason,
            "events_sha256": events_sha256,
            "run_status": "completed",
        }
        code = ("PROVIDER_MODEL_UNATTESTED" if not identity_verified
                else "TOOL_CALLS_PRESENT" if error.reason == "TOOL_CALLS_PRESENT"
                else "APPROVAL_INTERVENED" if error.reason == "APPROVAL_INTERVENED"
                else "AUXILIARY_ACCOUNTING_UNATTESTED" if error.reason == "AUXILIARY_ACCOUNTING_UNATTESTED"
                else "EXECUTION_ISOLATION_UNVERIFIED")
        raise RunsError(code, metrics=detail) from None
    except RunsError:
        # A missing/truncated SSE history is an isolation failure, not proof of
        # a provider identity failure. Reconcile state.db separately to classify it.
        try:
            identity = reader.read_session_usage(
                run_id=run_id, session_id=session_id,
                run_created_at=run_created_at, run_updated_at=run_updated_at,
                runtime_provider=runtime_provider, runtime_model=runtime_model,
            )
        except HermesStateEvidenceError as error:
            detail = error.metrics | {
                "run_id": run_id, "physical_session_id": session_id,
                "provider_requested": provider, "model_requested": model_requested,
                "identity_verified": False, "identity_verification_reason": error.reason,
                "execution_provenance": "HERMES_STATE_DB", "isolation_verified": False,
            }
            raise RunsError("PROVIDER_MODEL_UNATTESTED", metrics=detail) from None
        detail = identity | {
            "run_id": run_id, "provider_requested": provider, "model_requested": model_requested,
            "identity_verified": True,
            "isolation_verified": False,
            "isolation_verification_reason": "RUN_EVENTS_UNATTESTED",
        }
        raise RunsError("EXECUTION_ISOLATION_UNVERIFIED", metrics=detail) from None

    if evidence["provider_executed"] != provider or evidence["model_executed"] != model_requested:
        detail = evidence | {
            "provider_requested": provider,
            "model_requested": model_requested,
            "identity_verified": False,
            "identity_verification_reason": "REQUESTED_EXECUTED_IDENTITY_MISMATCH",
            "isolation_verified": False,
            "isolation_verification_reason": "REQUESTED_EXECUTED_IDENTITY_MISMATCH",
            "events_sha256": events_sha256,
        }
        raise RunsError("PROVIDER_MODEL_UNATTESTED", metrics=detail)

    visible = measure_visible_output(output.encode("utf-8"))
    visible = visible or {}
    return BackendReply(
        output=output.encode("utf-8"),
        model_executed=evidence["model_executed"],
        input_tokens=evidence["input_tokens"],
        output_tokens=evidence["output_tokens"],
        input_tokens_scope="HERMES_SESSION",
        output_tokens_scope="HERMES_SESSION",
        visible_output_tokens=visible.get("visible_output_tokens"),
        visible_output_chars=visible.get("visible_output_chars"),
        envelope_output_tokens=visible.get("envelope_output_tokens"),
        envelope_output_chars=visible.get("envelope_output_chars"),
        reasoning_tokens=evidence["main_usage"].get("reasoning_tokens", 0)
            + sum(item.get("reasoning_tokens", 0) for item in evidence["auxiliary_usage"].values()),
        total_tokens=evidence["total_tokens"],
        cache_read_tokens=evidence["main_usage"].get("cache_read_tokens", 0)
            + sum(item.get("cache_read_tokens", 0) for item in evidence["auxiliary_usage"].values()),
        cache_write_tokens=evidence["main_usage"].get("cache_write_tokens", 0)
            + sum(item.get("cache_write_tokens", 0) for item in evidence["auxiliary_usage"].values()),
        provider_requested=provider,
        model_requested=model_requested,
        provider_executed=evidence["provider_executed"],
        physical_session_id=evidence["physical_session_id"],
        execution_provenance=evidence["execution_provenance"],
        identity_verified=evidence["identity_verified"],
        identity_verification_reason=evidence["identity_verification_reason"],
        isolation_verified=evidence["isolation_verified"],
        run_id=run_id,
        skill_sha256=skill_sha256,
        tool_call_count=evidence["tool_call_count"],
        approval_event_count=evidence["approval_event_count"],
        events_sha256=events_sha256,
        main_usage=evidence["main_usage"],
        auxiliary_usage=evidence["auxiliary_usage"],
        main_api_call_count=evidence["main_api_call_count"],
        auxiliary_api_call_count=evidence["auxiliary_api_call_count"],
        auxiliary_input_tokens=evidence["auxiliary_input_tokens"],
        auxiliary_output_tokens=evidence["auxiliary_output_tokens"],
        estimated_total_cost_usd=evidence["estimated_total_cost_usd"],
        actual_total_cost_usd=evidence["actual_total_cost_usd"],
        total_cost_usd=evidence["total_cost_usd"],
        total_cost_basis=evidence["total_cost_basis"],
        auxiliary_accounting_status=evidence["auxiliary_accounting_status"],
        usage_observed_at=evidence["usage_observed_at"],
    )


def hermes_loopback_advisory_backend(
    credentials_directory,
    provider: str,
    *,
    port: int | None = None,
    poll_interval_s: float = POLL_INTERVAL_S,
    public_only: bool = True,
):
    """Build a bounded loopback-only Hermes Runs advisory backend (default 127.0.0.1:8642).

    Never reads credentials until invocation, never probes a listening socket,
    never approves waiting_for_approval runs, and always enforces ZERO-tier block
    and strict provider/model echo validation.
    """
    from .advisory_types import NativeHermesAdvisoryBackend

    if not isinstance(provider, str) or not IDENTITY.fullmatch(provider):
        raise RunsError("RUNS_REQUEST_MODEL")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise RunsError("RUNS_PORT_INVALID")
    if not isinstance(poll_interval_s, (int, float)) or not 0 < poll_interval_s <= 1.0:
        raise RunsError("RUNS_POLL_INTERVAL_INVALID")
    if type(public_only) is not bool:
        raise RunsError("RUNS_PUBLIC_ONLY_INVALID")

    client = HermesRunsClient(credentials_directory, port=port) if credentials_directory is not None else None

    def invoke(prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        if client is None or type(prompt) is not bytes or estimate_tokens(prompt) + estimate_tokens(ADVISORY_V2_INSTRUCTIONS) > max_input_tokens:
            raise RunsError("ADVISORY_NATIVE_HOST_UNAVAILABLE")
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise RunsError("RUNS_WIRE_DEADLINE")
        parsed = json_body(prompt)
        if type(parsed) is not dict:
            raise RunsError("RUNS_REQUEST_INPUT")
        tier = parsed.get("routing_tier")
        request = make_tiered_advisory_request(
            prompt, provider=provider, model=model_requested, routing_tier=tier,
        )
        return run_advisory_request(
            client, request, provider=provider, model_requested=model_requested,
            timeout_ms=timeout_ms, poll_interval_s=poll_interval_s,
            require_execution_evidence=False,
        )

    from .advisory_types import estimate_tokens
    invoke.input_overhead = estimate_tokens(ADVISORY_V2_INSTRUCTIONS)
    invoke.provider = provider
    return NativeHermesAdvisoryBackend(invoke, public_only=public_only)


def hermes_market_review_backend(credentials_directory, provider, *, port=None, poll_interval_s=POLL_INTERVAL_S):
    """The market-only contract uses its own Runs session and never creates a candidate."""
    if not isinstance(provider, str) or not IDENTITY.fullmatch(provider):
        raise RunsError("RUNS_REQUEST_MODEL")
    client = HermesRunsClient(credentials_directory, port=port)

    def invoke(prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        from .advisory_types import estimate_tokens

        if not isinstance(model_requested, str) or not IDENTITY.fullmatch(model_requested):
            raise RunsError("RUNS_REQUEST_MODEL")
        if type(prompt) is not bytes or estimate_tokens(prompt) + estimate_tokens(MARKET_REVIEW_INSTRUCTIONS) > max_input_tokens:
            raise RunsError("RUNS_REQUEST_INPUT")
        body = {
            "provider": provider, "model": model_requested,
            "instructions": MARKET_REVIEW_INSTRUCTIONS,
            "input": prompt.decode("utf-8"),
        }
        request = _run_request(body, "market-review-v1", MARKET_REVIEW_SESSION)
        return run_advisory_request(
            client, request, provider=provider, model_requested=model_requested, timeout_ms=timeout_ms,
            poll_interval_s=poll_interval_s, require_execution_evidence=False,
        )

    from .advisory_types import estimate_tokens
    invoke.input_overhead = estimate_tokens(MARKET_REVIEW_INSTRUCTIONS)
    invoke.provider = provider
    return invoke


def hermes_v3_backend(credentials_directory, provider, *, skill_directory, port=None,
                      poll_interval_s=POLL_INTERVAL_S, session_scope=None):
    """Shared native Runs backend for the three advisory scopes; no provider probe/spend at build."""
    from .advisory_types import estimate_tokens
    from .advisory_v3 import REQUEST, SKILL_VERSION, TIER_LIMITS, load_skill

    if not isinstance(provider, str) or not IDENTITY.fullmatch(provider):
        raise RunsError("RUNS_REQUEST_MODEL")
    if session_scope is not None and (not isinstance(session_scope, str) or not SHA.fullmatch(session_scope)):
        raise RunsError("ADVISORY_V3_NATIVE_BINDING")
    skill, skill_sha256 = load_skill(skill_directory)
    client = HermesRunsClient(credentials_directory, port=port)

    instructions = (
        "Use only the supplied public-market evidence. No tools, memory, external retrieval or trades. "
        "Output exactly the requested JSON. Do not invoke tools or request approvals.\n"
        "Skill SHA-256: " + skill_sha256 + "\n" + skill
    )

    def invoke(prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        parsed = json_body(prompt)
        if (type(parsed) is not dict or parsed.get("schema") != REQUEST
                or parsed.get("skill_version") != SKILL_VERSION or parsed.get("skill_sha256") != skill_sha256
                or parsed.get("tier") not in TIER_LIMITS
                or not isinstance(parsed.get("request_id"), str) or not SHA.fullmatch(parsed["request_id"])
                or not isinstance(model_requested, str) or not IDENTITY.fullmatch(model_requested)):
            raise RunsError("ADVISORY_V3_NATIVE_BINDING")
        if estimate_tokens(prompt) + estimate_tokens(instructions) > max_input_tokens:
            raise RunsError("ADVISORY_V3_NATIVE_INPUT_BUDGET")
        body = {"provider": provider, "model": model_requested, "instructions": instructions,
                "input": prompt.decode("utf-8")}
        # The Session Key binds the full request body (including the loaded Skill SHA).
        # Same body => same key/idempotent replay; any changed input/Skill => new physical session.
        identity = body if session_scope is None else [session_scope, body]
        session_fingerprint = sha256(encode(identity).encode("utf-8")).hexdigest()
        session_key = "quant:advisory:v3:" + session_fingerprint
        request = _run_request(body, "advisory-v3", session_key)
        return run_advisory_request(client, request, provider=provider, model_requested=model_requested,
                                    timeout_ms=timeout_ms, poll_interval_s=poll_interval_s,
                                    skill_sha256=skill_sha256)

    invoke.input_overhead = estimate_tokens(instructions)
    invoke.skill_sha256 = skill_sha256
    invoke.skill_digest = skill_sha256
    invoke.provider = provider
    return invoke
