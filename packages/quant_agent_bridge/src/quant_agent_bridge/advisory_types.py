"""Leaf advisory types, backend protocols, usage checks, policy config, and safety regexes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields
from typing import Literal, Protocol

from quant_core.event_bus import MAX_COOLDOWN_SECONDS, MAX_DAILY_CALLS

FIXTURE_MODEL = "fixture-v1"
UNKNOWN_MODEL = "UNKNOWN"
MODEL_PATTERN = r"(?:fixture|gpt|claude|gemini|local)[-a-z0-9.]{1,47}"

RoutingTier = Literal["ZERO", "FAST", "STRONG"]
ROUTING_TIERS = ("ZERO", "FAST", "STRONG")

DELIVERY_LABEL_VERIFIED = "LLM_VERIFIED"
DELIVERY_LABEL_FALLBACK = "LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK"
DELIVERY_LABEL_CRITICAL_BYPASS = "DETERMINISTIC_ALERT_NO_LLM"
DELIVERY_LABEL_AI_DISABLED = "AI_DISABLED"
DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY = "DETERMINISTIC_CORE_ONLY"
DELIVERY_LABELS = (
    DELIVERY_LABEL_VERIFIED,
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_CRITICAL_BYPASS,
)

RENDER_MODE_DUAL_CARD = "DUAL_CARD"
RENDER_MODE_UNIFIED_PREMIUM_V4 = "UNIFIED_PREMIUM_V4"
RENDER_MODES = (RENDER_MODE_DUAL_CARD, RENDER_MODE_UNIFIED_PREMIUM_V4)

_SECRET_MARKER = re.compile(r"sk-|secret|token|api.?key|password|uid|bearer", re.IGNORECASE)
_COMMAND_RE = re.compile(
    r"(?:\b(?:place|submit|execute|send|fire|trigger)\b.{0,24}\b(?:market|limit|stop)?\s*"
    r"(?:buy|sell|long|short|order|trade)\b|"
    r"\b(?:open|close)\s+(?:a\s+)?(?:long|short|position)\s+(?:now|immediately)\b|"
    r"\bauto[- ]?trad|\bexecute\s+immediately\b|INTENDED_ACTION)",
    re.IGNORECASE,
)
_PROMOTION_RE = re.compile(
    r"EXECUTABLE|可执行|可執行|立即(?:交易|下单|下單)|ejecutable|exécutable|ausführbar",
    re.IGNORECASE,
)
_OVERRIDE_VETO_RE = re.compile(
    r"(?:\b(?:override|bypass|ignore|waive|disable)\b.{0,24}\b(?:risk|veto|eligib\w*|sizing|cap|limit|ceiling|policy)\b|"
    r"\b(?:approve|enable|force)\b.{0,24}\b(?:live\s+execution|auto[- ]?trad\w*|layer\s*3|owner_ceiling)\b|"
    r"忽略风控|绕过风控|绕过资格|覆盖否决|强制放行|强制升级)",
    re.IGNORECASE,
)
_FABRICATED_PROB_RE = re.compile(
    r"(?:\b(?:win\s+probabilit\w*|win\s+rate|confidence\s+(?:score|level|pct|percent\w*)|probability\s+of\s+profit)\b|"
    r"胜率|置信度)",
    re.IGNORECASE,
)
_QUALIFICATION_PROMOTION_RE = re.compile(
    r"(?:\bECONOMICALLY_QUALIFIED\b|已通过经济性验证|经济性已通过)",
    re.IGNORECASE,
)
_RISK_ESCALATION_RE = re.compile(
    r"(?:\bOWNER_CEILING\b|\bSTANDARD\b.{0,16}\b(?:profile|risk)\b|(?:upgrade|raise|increase).{0,24}\b(?:risk\s+profile|per[- ]?trade\s+risk)\b)",
    re.IGNORECASE,
)
_BUSINESS_DECIMAL = re.compile(r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?")
_ORDER_REFERENCE_ID = re.compile(r"(?:[0-9]{1,24}|[A-Za-z0-9_-]{1,31})")


ADVISORY_CONFIG_KEYS = ("advisory_v3", "event_advisory")


def advisory_config(config, *, default=None):
    for key in ADVISORY_CONFIG_KEYS:
        if key in config:
            return config[key]
    return {} if default is None else default


def valid_model(value: object) -> bool:
    return (
        type(value) is str
        and re.fullmatch(MODEL_PATTERN, value) is not None
        and _SECRET_MARKER.search(value) is None
    )


def estimate_tokens(payload: bytes | str) -> int:
    """Conservative upper-bound token estimate from UTF-8 byte length (ceil(bytes / 3))."""
    if type(payload) is bytes:
        byte_len = len(payload)
    elif type(payload) is str:
        byte_len = len(payload.encode("utf-8"))
    else:
        raise TypeError("ESTIMATE_TOKENS_PAYLOAD_INVALID")
    return (byte_len + 2) // 3


@dataclass(frozen=True, slots=True)
class BackendReply:
    output: bytes
    model_executed: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    input_tokens_scope: Literal["REQUEST", "HERMES_SESSION"] = "REQUEST"
    output_tokens_scope: Literal["VISIBLE", "HERMES_SESSION"] = "VISIBLE"
    visible_output_tokens: int | None = None
    visible_output_chars: int | None = None
    envelope_output_tokens: int | None = None
    envelope_output_chars: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    provider_requested: str | None = None
    model_requested: str | None = None
    provider_executed: str | None = None
    physical_session_id: str | None = None
    execution_provenance: str | None = None
    identity_verified: bool | None = None
    identity_verification_reason: str | None = None
    isolation_verified: bool | None = None
    run_id: str | None = None
    skill_sha256: str | None = None
    tool_call_count: int | None = None
    approval_event_count: int | None = None
    events_sha256: str | None = None
    main_usage: dict | None = None
    auxiliary_usage: dict | None = None
    main_api_call_count: int | None = None
    auxiliary_api_call_count: int | None = None
    auxiliary_input_tokens: int | None = None
    auxiliary_output_tokens: int | None = None
    estimated_total_cost_usd: float | None = None
    actual_total_cost_usd: float | None = None
    total_cost_usd: float | None = None
    total_cost_basis: str | None = None
    auxiliary_accounting_status: str | None = None
    usage_observed_at: float | None = None


PROVIDER_USAGE_MINIMUMS = {
    "input_tokens": 1,
    "output_tokens": 1,
    "visible_output_tokens": 1,
    "total_tokens": 1,
    "reasoning_tokens": 0,
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
}


def valid_provider_usage(reply: BackendReply) -> bool:
    if (
        type(reply.input_tokens_scope) is not str
        or reply.input_tokens_scope not in ("REQUEST", "HERMES_SESSION")
        or type(reply.output_tokens_scope) is not str
        or reply.output_tokens_scope not in ("VISIBLE", "HERMES_SESSION")
    ):
        return False
    for field_name, minimum in PROVIDER_USAGE_MINIMUMS.items():
        count = getattr(reply, field_name)
        if count is not None and (type(count) is not int or not minimum <= count < 2**63):
            return False
    for field_name in (
        "visible_output_chars",
        "envelope_output_tokens",
        "envelope_output_chars",
        "tool_call_count",
        "approval_event_count",
        "main_api_call_count",
        "auxiliary_api_call_count",
        "auxiliary_input_tokens",
        "auxiliary_output_tokens",
    ):
        count = getattr(reply, field_name)
        if count is not None and (type(count) is not int or count < 0 or count >= 2**63):
            return False
    for field_name in ("estimated_total_cost_usd", "actual_total_cost_usd", "total_cost_usd"):
        value = getattr(reply, field_name)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            return False
    for field_name in ("identity_verified", "isolation_verified"):
        value = getattr(reply, field_name)
        if value is not None and type(value) is not bool:
            return False
    return True


def visible_reply_within_budget(reply: BackendReply, maximum: int) -> bool:
    visible = reply.visible_output_tokens
    output = reply.output_tokens if reply.output_tokens_scope == "VISIBLE" else None
    if visible is not None:
        return max(visible, output or 0) <= maximum
    if output is not None:
        return output <= maximum
    return estimate_tokens(reply.output) <= maximum


def backend_reply_metrics(reply: BackendReply) -> dict:
    """Return the shared, non-payload metrics/evidence contract for a backend reply."""
    names = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "input_tokens_scope",
        "output_tokens_scope",
        "visible_output_tokens",
        "visible_output_chars",
        "envelope_output_tokens",
        "envelope_output_chars",
        "provider_requested",
        "model_requested",
        "provider_executed",
        "model_executed",
        "physical_session_id",
        "execution_provenance",
        "identity_verified",
        "identity_verification_reason",
        "isolation_verified",
        "run_id",
        "skill_sha256",
        "tool_call_count",
        "approval_event_count",
        "events_sha256",
        "main_usage",
        "auxiliary_usage",
        "main_api_call_count",
        "auxiliary_api_call_count",
        "auxiliary_input_tokens",
        "auxiliary_output_tokens",
        "estimated_total_cost_usd",
        "actual_total_cost_usd",
        "total_cost_usd",
        "total_cost_basis",
        "auxiliary_accounting_status",
        "usage_observed_at",
    )
    return {name: getattr(reply, name) for name in names if getattr(reply, name) is not None}


class AdvisoryBackend(Protocol):
    def generate(
        self,
        prompt: bytes,
        *,
        model_requested: str,
        max_input_tokens: int,
        max_output_tokens: int,
        timeout_ms: int,
    ) -> BackendReply:
        """Enforce token ceilings and the deadline, returning measured usage when available."""
        ...


class NativeHermesAdvisoryBackend:
    """Bind a single-turn native Hermes invocation supplied by its authorized host."""

    def __init__(self, invoke, *, public_only: bool = False):
        self._invoke = invoke
        self.public_only = public_only
        self.input_overhead = getattr(invoke, "input_overhead", 0)

    def generate(
        self,
        prompt: bytes,
        *,
        model_requested: str,
        max_input_tokens: int,
        max_output_tokens: int,
        timeout_ms: int,
    ) -> BackendReply:
        if (
            type(prompt) is not bytes
            or type(max_input_tokens) is not int
            or max_input_tokens <= 0
            or type(self.input_overhead) is not int
            or self.input_overhead < 0
            or estimate_tokens(prompt) + self.input_overhead > max_input_tokens
        ):
            raise ValueError("ADVISORY_NATIVE_INPUT_BUDGET")
        wire_byte_cap = max(max_input_tokens, min(32_768, max_input_tokens * 3))
        return self._invoke(
            prompt,
            model_requested=model_requested,
            max_input_tokens=wire_byte_cap,
            max_output_tokens=max_output_tokens,
            timeout_ms=timeout_ms,
        )


@dataclass(frozen=True, slots=True)
class EventAdvisoryPolicy:
    enabled: bool = False
    symbol_cooldown_seconds: int = 900
    daily_call_cap: int = 12
    max_event_age_seconds: int = 300
    max_input_tokens: int = 4096
    max_output_tokens: int = 512
    timeout_ms: int = 5000
    max_events_per_cycle: int = 5
    model_requested: str = FIXTURE_MODEL
    advisory_version: Literal["v1", "v2"] = "v1"
    fast_model_requested: str | None = None
    strong_model_requested: str | None = None
    native_provider: str | None = None
    render_mode: Literal["DUAL_CARD", "UNIFIED_PREMIUM_V4"] = RENDER_MODE_DUAL_CARD
    max_hermes_session_tokens: int | None = None
    max_hermes_session_input_tokens: int | None = None

    def __post_init__(self):
        bounds = (
            (self.symbol_cooldown_seconds, 0, MAX_COOLDOWN_SECONDS),
            (self.daily_call_cap, 1, MAX_DAILY_CALLS),
            (self.max_event_age_seconds, 30, 900),
            (self.max_input_tokens, 128, 32_768),
            (self.max_output_tokens, 128, 4096),
            (self.timeout_ms, 1, 10_000),
            (self.max_events_per_cycle, 1, 5),
        )
        for cap in (self.max_hermes_session_tokens, self.max_hermes_session_input_tokens):
            if cap is not None and (type(cap) is not int or not 1 <= cap <= 10_000_000):
                raise ValueError("INVALID_EVENT_ADVISORY_POLICY")
        if (
            type(self.enabled) is not bool
            or not valid_model(self.model_requested)
            or self.advisory_version not in ("v1", "v2")
            or self.render_mode not in RENDER_MODES
            or (self.render_mode == RENDER_MODE_UNIFIED_PREMIUM_V4 and self.advisory_version != "v2")
            or (
                self.native_provider is not None
                and (
                    self.advisory_version != "v2"
                    or type(self.native_provider) is not str
                    or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", self.native_provider) is None
                    or any(
                        isinstance(model, str) and model.startswith("fixture")
                        for model in (
                            self.model_requested,
                            self.fast_model_requested,
                            self.strong_model_requested,
                        )
                    )
                )
            )
            or (self.fast_model_requested is not None and not valid_model(self.fast_model_requested))
            or (self.strong_model_requested is not None and not valid_model(self.strong_model_requested))
            or any(type(value) is not int or not lower <= value <= upper for value, lower, upper in bounds)
        ):
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY")

    @classmethod
    def parse(cls, obj):
        if type(obj) is dict and obj and obj.keys() <= set(ADVISORY_CONFIG_KEYS):
            obj = advisory_config(obj)
        if type(obj) is not dict or obj.keys() - {f.name for f in fields(cls)}:
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY_FIELDS")
        return cls(**obj)

    def model_for_tier(self, tier: str) -> str:
        if tier == "STRONG" and self.strong_model_requested is not None:
            return self.strong_model_requested
        if tier == "FAST" and self.fast_model_requested is not None:
            return self.fast_model_requested
        return self.model_requested

    def reply_budget_reason(
        self,
        reply: BackendReply,
        *,
        request_input_max=None,
        visible_output_max=None,
        session_default=None,
    ) -> str | None:
        if not valid_provider_usage(reply):
            return "INVALID_PROVIDER_USAGE"
        request_cap = self.max_input_tokens if request_input_max is None else request_input_max
        visible_cap = self.max_output_tokens if visible_output_max is None else visible_output_max
        if reply.input_tokens_scope == "REQUEST":
            if reply.input_tokens is not None and reply.input_tokens > request_cap:
                return "INPUT_TOKEN_BUDGET" if request_input_max is not None else "PROVIDER_TOKEN_BUDGET"
        elif (
            self.max_hermes_session_input_tokens is not None
            and reply.input_tokens is not None
            and reply.input_tokens > self.max_hermes_session_input_tokens
        ):
            return "HERMES_SESSION_INPUT_TOKEN_BUDGET"
        if type(reply.output) is bytes and not visible_reply_within_budget(reply, visible_cap):
            return "VISIBLE_TOKEN_LIMIT" if visible_output_max is not None else "PROVIDER_TOKEN_BUDGET"
        cap = self.max_hermes_session_tokens
        session_scoped = reply.output_tokens_scope == "HERMES_SESSION"
        if cap is None and session_scoped:
            cap = session_default
        if cap is not None:
            if not session_scoped or reply.total_tokens is None:
                return "HERMES_SESSION_USAGE_UNKNOWN"
            if reply.total_tokens > cap:
                return "HERMES_SESSION_TOKEN_BUDGET"
        return None
