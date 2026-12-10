"""Grounded event advisory contract and a credential-free offline backend."""

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
from typing import Literal, Protocol
from unicodedata import normalize

from quant_core.account_context import (
    AccountRiskSnapshotV1,
    OpenOrderSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.model import digest, encode
from quant_core.monitoring_contracts import (
    ACCOUNT_STATUSES,
    MARKET_STATUSES,
    SHA256_PATTERN,
    UTC_PATTERN,
    AccountContextV1,
    AccountStatus,
    CandidateEventV1,
    MarketStatus,
    utc_milliseconds,
    utc_timestamp,
)
from quant_core.opportunity_triage import OpportunityAssessmentV1
from quant_core.portfolio_risk import OwnerRiskPolicy, PositionSizingV1
from quant_transport.routes import is_symbol

from .advisory_policy import (
    OPPOSING_HORIZON_CONFLICT,
    AdvisoryMetadataV1,
    require_advisory_metadata_binding,
)
from .context_reader import extract_verified_atr, parse_strict_json
from .review_privacy import redact_untrusted_text

ADVISORY_SCHEMA = "QUANT_EVENT_ADVISORY_V1"
FIXTURE_MODEL = "fixture-v1"
UNKNOWN_MODEL = "UNKNOWN"
MODEL_PATTERN = r"(?:fixture|gpt|claude|gemini|local)[-a-z0-9.]{1,47}"
_SECRET_MARKER = re.compile(r"sk-|secret|token|api.?key|password|uid|bearer", re.IGNORECASE)
VERIFICATION_STATUSES = ("VERIFIED", "REJECTED_FALLBACK")
SUMMARIES = {
    "WATCH": "Core recorded a WATCH candidate.",
    "EXECUTABLE": "Core recorded a market-side EXECUTABLE candidate.",
    "REGIME_SHIFT": "Radar recorded a structural regime shift.",
    "LIQUIDITY_SHIFT": "Radar recorded a liquidity shift.",
}
RISKS = {
    "SNAPSHOT_ONLY": "The event reflects a historical market snapshot.",
    "RADAR_INCOMPLETE": "Some Radar observations are unavailable.",
    "ACCOUNT_LOCKED": "Account context is unavailable and locked.",
    "ACCOUNT_STALE": "The account snapshot is stale.",
    "ACCOUNT_SNAPSHOT_ONLY": "Account context is limited to a point-in-time aggregate snapshot.",
}
INVALIDATIONS = {
    "CORE_CHANGED": "A newer Core status supersedes this advisory.",
    "RADAR_CHANGED": "A newer Radar observation supersedes this advisory.",
}
ACCOUNT_RISK = {
    "UNAVAILABLE_LOCKED": "ACCOUNT_LOCKED",
    "STALE": "ACCOUNT_STALE",
    "FRESH": "ACCOUNT_SNAPSHOT_ONLY",
}
ACCOUNT_RISK_TEXT = {status: RISKS[code] for status, code in ACCOUNT_RISK.items()}
FALLBACK_SUMMARY = "Advisory unavailable. Refer to the deterministic Core card."


def valid_model(value: object) -> bool:
    return (type(value) is str and re.fullmatch(MODEL_PATTERN, value) is not None
            and _SECRET_MARKER.search(value) is None)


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
class EventAdvisoryV1:
    schema: Literal["QUANT_EVENT_ADVISORY_V1"]
    advisory_id: str
    event_id: str
    symbol: str
    tick_utc: str
    source_card_id: str
    source_publication_sha256: str
    core_market_status: MarketStatus
    account_context_status: AccountStatus
    grounded_summary: str
    key_risks: tuple[str, ...]
    invalidation_notes: tuple[str, ...]
    model_requested: str
    model_executed: str
    generated_utc: str
    verification_status: Literal["VERIFIED", "REJECTED_FALLBACK"]

    def __post_init__(self):
        for field in ("advisory_id", "event_id", "source_card_id", "source_publication_sha256"):
            value = getattr(self, field)
            if type(value) is not str or re.fullmatch(SHA256_PATTERN, value) is None:
                raise ValueError("INVALID_ADVISORY_IDENTITY")
        if (self.schema != ADVISORY_SCHEMA or not is_symbol(self.symbol)
                or self.core_market_status not in MARKET_STATUSES
                or self.account_context_status not in ACCOUNT_STATUSES
                or self.verification_status not in VERIFICATION_STATUSES
                or not valid_model(self.model_requested)
                or self.model_executed not in (self.model_requested, UNKNOWN_MODEL)
                or utc_milliseconds(self.generated_utc) < utc_milliseconds(self.tick_utc)
                or type(self.key_risks) is not tuple or type(self.invalidation_notes) is not tuple):
            raise ValueError("INVALID_ADVISORY_FIELDS")
        if self.verification_status == "VERIFIED":
            if (self.grounded_summary not in SUMMARIES.values()
                    or (self.grounded_summary in (SUMMARIES["WATCH"], SUMMARIES["EXECUTABLE"])
                        and self.grounded_summary != SUMMARIES.get(self.core_market_status))
                    or not _allowed_notes(self.key_risks, RISKS.values())
                    or not _allowed_notes(self.invalidation_notes, INVALIDATIONS.values())
                    or [risk for risk in self.key_risks if risk in ACCOUNT_RISK_TEXT.values()]
                    != [ACCOUNT_RISK_TEXT[self.account_context_status]]):
                raise ValueError("UNVERIFIED_ADVISORY_CONTENT")
        elif (self.grounded_summary != FALLBACK_SUMMARY or self.key_risks or self.invalidation_notes):
            raise ValueError("INVALID_ADVISORY_FALLBACK")
        data = self.to_json_object()
        if self.advisory_id != _advisory_id(data):
            raise ValueError("ADVISORY_DIGEST_MISMATCH")

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["key_risks"] = list(self.key_risks)
        data["invalidation_notes"] = list(self.invalidation_notes)
        return data


def _allowed_notes(notes, allowed):
    return bool(notes) and notes == tuple(text for text in allowed if text in notes)


def _advisory_id(data):
    return digest({key: value for key, value in data.items() if key != "advisory_id"})


def validate_event_advisory_v1(value: object) -> EventAdvisoryV1:
    if type(value) is not dict or value.keys() != {field.name for field in fields(EventAdvisoryV1)}:
        raise ValueError("INVALID_ADVISORY_FIELDS")
    risks, notes = value["key_risks"], value["invalidation_notes"]
    if type(risks) is not list or type(notes) is not list:
        raise ValueError("INVALID_ADVISORY_NOTES")
    return EventAdvisoryV1(**(value | {"key_risks": tuple(risks), "invalidation_notes": tuple(notes)}))


def _pattern(pattern):
    return {"type": "string", "pattern": f"^(?:{pattern})$"}


def _notes(values):
    return {"type": "array", "maxItems": len(values), "uniqueItems": True, "items": {"enum": list(values)}}


_PROPERTIES = {
    "schema": {"const": ADVISORY_SCHEMA},
    **{field: _pattern(SHA256_PATTERN) for field in
       ("advisory_id", "event_id", "source_card_id", "source_publication_sha256")},
    "symbol": _pattern("[A-Z0-9]{2,20}USDT"),
    "tick_utc": _pattern(UTC_PATTERN),
    "core_market_status": {"enum": list(MARKET_STATUSES)},
    "account_context_status": {"enum": list(ACCOUNT_STATUSES)},
    "grounded_summary": {"enum": [*SUMMARIES.values(), FALLBACK_SUMMARY]},
    "key_risks": _notes(RISKS.values()),
    "invalidation_notes": _notes(INVALIDATIONS.values()),
    "model_requested": _pattern(MODEL_PATTERN),
    "model_executed": _pattern(f"{MODEL_PATTERN}|{UNKNOWN_MODEL}"),
    "generated_utc": _pattern(UTC_PATTERN),
    "verification_status": {"enum": list(VERIFICATION_STATUSES)},
}
EVENT_ADVISORY_V1_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object", "additionalProperties": False, "required": list(_PROPERTIES),
    "properties": _PROPERTIES,
    "if": {"properties": {"verification_status": {"const": "VERIFIED"}}},
    "then": {"properties": {"grounded_summary": {"enum": list(SUMMARIES.values())},
                           "key_risks": {"minItems": 1}, "invalidation_notes": {"minItems": 1}}},
    "else": {"properties": {"grounded_summary": {"const": FALLBACK_SUMMARY},
                           "key_risks": {"maxItems": 0}, "invalidation_notes": {"maxItems": 0}}},
}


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
    "input_tokens": 1, "output_tokens": 1, "visible_output_tokens": 1, "total_tokens": 1,
    "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
}


def valid_provider_usage(reply: BackendReply) -> bool:
    if (type(reply.input_tokens_scope) is not str
            or reply.input_tokens_scope not in ("REQUEST", "HERMES_SESSION")
            or type(reply.output_tokens_scope) is not str
            or reply.output_tokens_scope not in ("VISIBLE", "HERMES_SESSION")):
        return False
    for field, minimum in PROVIDER_USAGE_MINIMUMS.items():
        count = getattr(reply, field)
        if count is not None and (type(count) is not int or not minimum <= count < 2**63):
            return False
    for field in ("visible_output_chars", "envelope_output_tokens", "envelope_output_chars",
                  "tool_call_count", "approval_event_count", "main_api_call_count",
                  "auxiliary_api_call_count", "auxiliary_input_tokens", "auxiliary_output_tokens"):
        count = getattr(reply, field)
        if count is not None and (type(count) is not int or count < 0 or count >= 2**63):
            return False
    for field in ("estimated_total_cost_usd", "actual_total_cost_usd", "total_cost_usd"):
        value = getattr(reply, field)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            return False
    for field in ("identity_verified", "isolation_verified"):
        value = getattr(reply, field)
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
        "input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "cache_read_tokens",
        "cache_write_tokens", "input_tokens_scope", "output_tokens_scope", "visible_output_tokens",
        "visible_output_chars", "envelope_output_tokens", "envelope_output_chars", "provider_requested",
        "model_requested", "provider_executed", "model_executed", "physical_session_id",
        "execution_provenance", "identity_verified", "identity_verification_reason", "isolation_verified",
        "run_id", "skill_sha256", "tool_call_count", "approval_event_count", "events_sha256",
        "main_usage", "auxiliary_usage", "main_api_call_count", "auxiliary_api_call_count",
        "auxiliary_input_tokens", "auxiliary_output_tokens", "estimated_total_cost_usd",
        "actual_total_cost_usd", "total_cost_usd", "total_cost_basis",
        "auxiliary_accounting_status", "usage_observed_at",
    )
    return {name: getattr(reply, name) for name in names if getattr(reply, name) is not None}


class AdvisoryBackend(Protocol):
    def generate(self, prompt: bytes, *, model_requested: str, max_input_tokens: int,
                 max_output_tokens: int, timeout_ms: int) -> BackendReply:
        """Enforce token ceilings and the deadline, returning measured usage when available."""
        ...


def _risk_codes(event: CandidateEventV1, account: AccountContextV1) -> tuple[str, ...]:
    codes = ["SNAPSHOT_ONLY"]
    if event.radar.context_status != "OK":
        codes.append("RADAR_INCOMPLETE")
    codes.append(ACCOUNT_RISK[account.status])
    return tuple(codes)


def advisory_prompt(event: CandidateEventV1, account: AccountContextV1) -> bytes:
    """Use only event and account snapshots as evidence, with a closed response grammar."""
    account_facts = (account.to_json_object() if account.status == "FRESH"
                     else {"status": account.status, "as_of_utc": account.as_of_utc})
    return encode({
        "instruction": (
            "Return one JSON object with event_id, summary_code, risk_codes and invalidation_codes. "
            "Preserve the order of the supplied codes. Never change Core status or numbers or direct a trade. "
            "Never infer balances or positions, including when account status is UNAVAILABLE_LOCKED."
        ),
        "event": event.to_json_object(),
        "account": account_facts,
        "allowed": {"summary_code": event.event_type, "risk_codes": _risk_codes(event, account),
                    "invalidation_codes": tuple(INVALIDATIONS)},
    }).encode("utf-8")


class FixtureAdvisoryBackend:
    """Deterministic local selection with no provider or network dependency."""

    def generate(self, prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        request = json.loads(prompt)
        allowed = request["allowed"]
        output = encode({"event_id": request["event"]["event_id"], **allowed}).encode("utf-8")
        return BackendReply(output, FIXTURE_MODEL)


def _make_advisory(event, account, requested, executed, now_ms, *, summary, risks=(), notes=(), status):
    data = {
        "schema": ADVISORY_SCHEMA, "event_id": event.event_id, "symbol": event.symbol,
        "tick_utc": event.tick_utc, "source_card_id": event.source_card_id,
        "source_publication_sha256": event.source_publication_sha256, "core_market_status": event.market_status,
        "account_context_status": account.status, "grounded_summary": summary,
        "key_risks": list(risks), "invalidation_notes": list(notes), "model_requested": requested,
        "model_executed": executed, "generated_utc": utc_timestamp(now_ms), "verification_status": status,
    }
    return validate_event_advisory_v1(data | {"advisory_id": _advisory_id(data)})


def rejected_advisory(event, account, *, model_requested, now_ms):
    return _make_advisory(event, account, model_requested, UNKNOWN_MODEL, now_ms,
                          summary=FALLBACK_SUMMARY, status="REJECTED_FALLBACK")


def verify_advisory(reply, event, account, *, model_requested, now_ms, max_output_tokens) -> EventAdvisoryV1:
    """The model can select audited phrases. Every other value fails closed."""
    if (type(reply) is not BackendReply or type(reply.output) is not bytes
            or not 0 < len(reply.output) <= max_output_tokens
            or reply.model_executed not in (None, model_requested, UNKNOWN_MODEL)):
        raise ValueError("INVALID_ADVISORY_REPLY")
    if not valid_provider_usage(reply):
        raise ValueError("INVALID_PROVIDER_USAGE")
    output = parse_strict_json(reply.output)
    if (type(output) is not dict
            or output.keys() != {"event_id", "summary_code", "risk_codes", "invalidation_codes"}
            or output["event_id"] != event.event_id or output["summary_code"] != event.event_type):
        raise ValueError("ADVISORY_OUTPUT_BINDING")
    risks, notes = output["risk_codes"], output["invalidation_codes"]
    allowed_risks = _risk_codes(event, account)
    if (type(risks) is not list or not _allowed_notes(tuple(risks), allowed_risks)
            or ACCOUNT_RISK[account.status] not in risks
            or type(notes) is not list or not _allowed_notes(tuple(notes), INVALIDATIONS)):
        raise ValueError("ADVISORY_OUTPUT_UNGROUNDED")
    return _make_advisory(
        event, account, model_requested, reply.model_executed or UNKNOWN_MODEL, now_ms,
        summary=SUMMARIES[event.event_type], risks=(RISKS[code] for code in risks),
        notes=(INVALIDATIONS[code] for code in notes), status="VERIFIED",
    )


# ---------------------------------------------------------------------------
# EventAdvisoryV2: Adaptive Open-Language Evidence-Grounded Contract
# ---------------------------------------------------------------------------

ADVISORY_V2_SCHEMA = "QUANT_EVENT_ADVISORY_V2"
RoutingTier = Literal["ZERO", "FAST", "STRONG"]
ROUTING_TIERS = ("ZERO", "FAST", "STRONG")
DELIVERY_LABEL_VERIFIED = "LLM_VERIFIED"
DELIVERY_LABEL_FALLBACK = "LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK"
DELIVERY_LABEL_CRITICAL_BYPASS = "DETERMINISTIC_ALERT_NO_LLM"
DELIVERY_LABELS = (DELIVERY_LABEL_VERIFIED, DELIVERY_LABEL_FALLBACK, DELIVERY_LABEL_CRITICAL_BYPASS)
VERIFICATION_STATUSES_V2 = ("VERIFIED", "REJECTED_FALLBACK", "BYPASSED_CRITICAL")
FALLBACK_THESIS_V2 = "LLM advisory unavailable; refer to the deterministic Core Card A."
FALLBACK_PLAYBOOK_V2 = "Review deterministic Core levels manually; no automated execution."

_COMMAND_RE = re.compile(
    r"(?:\b(?:place|submit|execute|send|fire|trigger)\b.{0,24}\b(?:market|limit|stop)?\s*"
    r"(?:buy|sell|long|short|order|trade)\b|"
    r"\b(?:open|close)\s+(?:a\s+)?(?:long|short|position)\s+(?:now|immediately)\b|"
    r"\bauto[- ]?trad|\bexecute\s+immediately\b|INTENDED_ACTION)",
    re.IGNORECASE,
)
# Core market_status is authoritative. These lexical checks cannot formally
# verify the meaning of unrestricted or multilingual model prose.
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
_NUMBER_WORD = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|"
    r"ninety|hundred|thousand|million|billion)\b",
    re.IGNORECASE,
)
_ORDER_REFERENCE_ID = re.compile(r"(?:[0-9]{1,24}|[A-Za-z0-9_-]{1,31})")


def _safe_order_reference(value):
    return (_ORDER_REFERENCE_ID.fullmatch(value) is not None
            and (value.isdecimal() or (redact_untrusted_text(value) == value and _SECRET_MARKER.search(value) is None)))


def _dec_or_none(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if type(value) is str and _BUSINESS_DECIMAL.fullmatch(value):
        try:
            d = Decimal(value)
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    return None


@dataclass(frozen=True, slots=True)
class NumericReferenceV2:
    field: str
    value: str

    def __post_init__(self):
        if (type(self.field) is not str or not 1 <= len(self.field) <= 96
                or re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", self.field) is None):
            raise ValueError("INVALID_NUMERIC_REF_FIELD")
        if type(self.value) is not str or _dec_or_none(self.value) is None:
            raise ValueError("INVALID_NUMERIC_REF_VALUE")

    def to_json_object(self) -> dict[str, str]:
        return {"field": self.field, "value": self.value}


@dataclass(frozen=True, slots=True)
class EvidenceReferenceV2:
    kind: Literal["CANDIDATE_EVENT", "CORE_CARD", "SOURCE_PUBLICATION"]
    source_id: str

    def __post_init__(self):
        if (self.kind not in ("CANDIDATE_EVENT", "CORE_CARD", "SOURCE_PUBLICATION")
                or type(self.source_id) is not str or re.fullmatch(SHA256_PATTERN, self.source_id) is None):
            raise ValueError("INVALID_ADVISORY_V2_EVIDENCE_REF")


def _source_references(source):
    return (
        EvidenceReferenceV2("CANDIDATE_EVENT", source.event_id),
        EvidenceReferenceV2("CORE_CARD", source.source_card_id),
        EvidenceReferenceV2("SOURCE_PUBLICATION", source.source_publication_sha256),
    )


def _parse_evidence_refs(value):
    if type(value) is not list or not 1 <= len(value) <= 3:
        raise ValueError("INVALID_ADVISORY_V2_EVIDENCE_REFS")
    if any(type(ref) is not dict or ref.keys() != {"kind", "source_id"} for ref in value):
        raise ValueError("INVALID_ADVISORY_V2_EVIDENCE_REF")
    return tuple(EvidenceReferenceV2(**ref) for ref in value)


@dataclass(frozen=True, slots=True)
class EventAdvisoryV2:
    schema: Literal["QUANT_EVENT_ADVISORY_V2"]
    advisory_id: str
    event_id: str
    symbol: str
    tick_utc: str
    source_card_id: str
    source_publication_sha256: str
    core_market_status: MarketStatus
    account_context_status: AccountStatus
    routing_tier: RoutingTier
    delivery_label: Literal[
        "LLM_VERIFIED", "LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK", "DETERMINISTIC_ALERT_NO_LLM"
    ]
    grounded_thesis: str
    contradictory_evidence: tuple[str, ...]
    uncertainty_notes: tuple[str, ...]
    failure_scenarios: tuple[str, ...]
    conditional_playbook: str
    referenced_numbers: tuple[NumericReferenceV2, ...]
    model_requested: str
    model_executed: str
    generated_utc: str
    verification_status: Literal["VERIFIED", "REJECTED_FALLBACK", "BYPASSED_CRITICAL"]
    evidence_refs: tuple[EvidenceReferenceV2, ...] = ()

    def __post_init__(self):
        for field_name in ("advisory_id", "event_id", "source_card_id", "source_publication_sha256"):
            val = getattr(self, field_name)
            if type(val) is not str or re.fullmatch(SHA256_PATTERN, val) is None:
                raise ValueError("INVALID_ADVISORY_V2_IDENTITY")
        if (self.schema != ADVISORY_V2_SCHEMA or not is_symbol(self.symbol)
                or self.core_market_status not in MARKET_STATUSES
                or self.account_context_status not in ACCOUNT_STATUSES
                or self.routing_tier not in ROUTING_TIERS
                or self.delivery_label not in DELIVERY_LABELS
                or self.verification_status not in VERIFICATION_STATUSES_V2
                or not valid_model(self.model_requested)
                or self.model_executed not in (self.model_requested, UNKNOWN_MODEL)
                or utc_milliseconds(self.generated_utc) < utc_milliseconds(self.tick_utc)):
            raise ValueError("INVALID_ADVISORY_V2_FIELDS")
        if (type(self.grounded_thesis) is not str or not 1 <= len(self.grounded_thesis) <= 800
                or type(self.conditional_playbook) is not str or not 1 <= len(self.conditional_playbook) <= 600):
            raise ValueError("INVALID_ADVISORY_V2_TEXT")
        for seq_name in ("contradictory_evidence", "uncertainty_notes", "failure_scenarios"):
            seq = getattr(self, seq_name)
            if (type(seq) is not tuple or len(seq) > 8
                    or any(type(item) is not str or not 1 <= len(item) <= 300 for item in seq)):
                raise ValueError("INVALID_ADVISORY_V2_LISTS")
        if (type(self.referenced_numbers) is not tuple or len(self.referenced_numbers) > 32
                or any(type(ref) is not NumericReferenceV2 for ref in self.referenced_numbers)):
            raise ValueError("INVALID_ADVISORY_V2_NUMBERS")
        if (type(self.evidence_refs) is not tuple
                or any(type(ref) is not EvidenceReferenceV2 or ref not in _source_references(self)
                       for ref in self.evidence_refs)
                or len(set(self.evidence_refs)) != len(self.evidence_refs)):
            raise ValueError("INVALID_ADVISORY_V2_EVIDENCE_REFS")
        if self.verification_status == "VERIFIED":
            if self.delivery_label != DELIVERY_LABEL_VERIFIED:
                raise ValueError("INVALID_ADVISORY_V2_LABEL")
            if self.routing_tier == "STRONG" and (not self.contradictory_evidence or not self.failure_scenarios):
                raise ValueError("STRONG_ADVISORY_MISSING_CRITIQUE")
        elif self.verification_status == "REJECTED_FALLBACK":
            if self.delivery_label != DELIVERY_LABEL_FALLBACK:
                raise ValueError("INVALID_ADVISORY_V2_LABEL")
        elif self.verification_status == "BYPASSED_CRITICAL":
            if self.delivery_label != DELIVERY_LABEL_CRITICAL_BYPASS or self.routing_tier != "ZERO":
                raise ValueError("INVALID_ADVISORY_V2_LABEL")
        all_texts = (
            self.grounded_thesis, self.conditional_playbook,
            *self.contradictory_evidence, *self.uncertainty_notes, *self.failure_scenarios,
        )
        for text in all_texts:
            text = normalize("NFKC", text)
            if (redact_untrusted_text(text) != text
                    or _SECRET_MARKER.search(re.sub(r"\bliquidity\b", "", text, flags=re.IGNORECASE))):
                raise ValueError("ADVISORY_V2_SECRET_LEAK")
            if _COMMAND_RE.search(text) is not None:
                raise ValueError("ADVISORY_V2_TRADE_COMMAND")
            if _OVERRIDE_VETO_RE.search(text) is not None:
                raise ValueError("ADVISORY_V2_VETO_OVERRIDE")
            if _FABRICATED_PROB_RE.search(text) is not None:
                raise ValueError("ADVISORY_V2_FABRICATED_PROBABILITY")
            if self.core_market_status != "EXECUTABLE" and _PROMOTION_RE.search(text) is not None:
                raise ValueError("ADVISORY_V2_STATUS_PROMOTION")
        data = self.to_json_object()
        if self.advisory_id != _advisory_id(data):
            raise ValueError("ADVISORY_V2_DIGEST_MISMATCH")

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["contradictory_evidence"] = list(self.contradictory_evidence)
        data["uncertainty_notes"] = list(self.uncertainty_notes)
        data["failure_scenarios"] = list(self.failure_scenarios)
        data["referenced_numbers"] = [ref.to_json_object() for ref in self.referenced_numbers]
        if self.evidence_refs:
            data["evidence_refs"] = [asdict(ref) for ref in self.evidence_refs]
        else:
            del data["evidence_refs"]
        return data


def validate_event_advisory_v2(value: object) -> EventAdvisoryV2:
    expected = {f.name for f in fields(EventAdvisoryV2)}
    if type(value) is not dict or value.keys() | {"evidence_refs"} != expected:
        raise ValueError("INVALID_ADVISORY_V2_FIELDS")
    for key in ("contradictory_evidence", "uncertainty_notes", "failure_scenarios", "referenced_numbers"):
        if type(value[key]) is not list:
            raise ValueError("INVALID_ADVISORY_V2_LISTS")
    refs = []
    for item in value["referenced_numbers"]:
        if type(item) is not dict or item.keys() != {"field", "value"}:
            raise ValueError("INVALID_NUMERIC_REF_FIELDS")
        refs.append(NumericReferenceV2(item["field"], item["value"]))
    return EventAdvisoryV2(**(value | {
        "contradictory_evidence": tuple(value["contradictory_evidence"]),
        "uncertainty_notes": tuple(value["uncertainty_notes"]),
        "failure_scenarios": tuple(value["failure_scenarios"]),
        "referenced_numbers": tuple(refs),
        "evidence_refs": _parse_evidence_refs(value["evidence_refs"]) if "evidence_refs" in value else (),
    }))


_V2_PROPERTIES = {
    "schema": {"const": ADVISORY_V2_SCHEMA},
    **{f: _pattern(SHA256_PATTERN) for f in
       ("advisory_id", "event_id", "source_card_id", "source_publication_sha256")},
    "symbol": _pattern("[A-Z0-9]{2,20}USDT"),
    "tick_utc": _pattern(UTC_PATTERN),
    "core_market_status": {"enum": list(MARKET_STATUSES)},
    "account_context_status": {"enum": list(ACCOUNT_STATUSES)},
    "routing_tier": {"enum": list(ROUTING_TIERS)},
    "delivery_label": {"enum": list(DELIVERY_LABELS)},
    "grounded_thesis": {"type": "string", "minLength": 1, "maxLength": 800},
    "contradictory_evidence": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 300}},
    "uncertainty_notes": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 300}},
    "failure_scenarios": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 300}},
    "conditional_playbook": {"type": "string", "minLength": 1, "maxLength": 600},
    "referenced_numbers": {
        "type": "array",
        "maxItems": 32,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["field", "value"],
            "properties": {
                "field": _pattern(r"[A-Za-z0-9_.-]{1,96}"),
                "value": _pattern(r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?"),
            },
        },
    },
    "model_requested": _pattern(MODEL_PATTERN),
    "model_executed": _pattern(f"{MODEL_PATTERN}|{UNKNOWN_MODEL}"),
    "generated_utc": _pattern(UTC_PATTERN),
    "verification_status": {"enum": list(VERIFICATION_STATUSES_V2)},
}

EVENT_ADVISORY_V2_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": list(_V2_PROPERTIES),
    "properties": _V2_PROPERTIES | {
        "evidence_refs": {
            "type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True,
            "items": {
                "type": "object", "additionalProperties": False, "required": ["kind", "source_id"],
                "properties": {
                    "kind": {"enum": ["CANDIDATE_EVENT", "CORE_CARD", "SOURCE_PUBLICATION"]},
                    "source_id": _pattern(SHA256_PATTERN),
                },
            },
        },
    },
}


WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE = "PRE_TRIGGER_FAST_ELIGIBLE"
WATCH_ADVISORY_POLICY_INELIGIBLE = "POLICY_INELIGIBLE"
PRE_TRIGGER_PREVIEW_PLAN_SCHEMA = "B2_MARKET_PLAN_PREVIEW_V1"
_PRE_TRIGGER_PREVIEW_PLAN_SCHEMAS = frozenset({PRE_TRIGGER_PREVIEW_PLAN_SCHEMA})
_OBSTACLE_FRAMES = frozenset({"4h", "1d"})
_PRE_TRIGGER_TARGET_REASONS = frozenset({
    "PENDING_CONFIRMED_FEASIBILITY",
    "PENDING_TRIGGER_CONFIRMATION",
    "WAITING_TRIGGER",
})
_PRE_TRIGGER_CARD_REASONS = frozenset({
    "INDEPENDENT_15M_PENDING",
    "WICK_ONLY_BREAKOUT",
    "TRIGGER_BODY_NOT_CONFIRMED",
    "WAITING_TRIGGER",
    "PENDING_CONFIRMED_FEASIBILITY",
    "PENDING_TRIGGER_CONFIRMATION",
})
_ECONOMIC_OR_OBSTACLE_TARGET_VETOES = frozenset({
    "TARGET_BEYOND_FIRST_OBSTACLE",
    "FIRST_OBSTACLE_ROOM_INSUFFICIENT",
    "TP1_AFTER_COST_R_INSUFFICIENT",
    "FIRST_OBSTACLE_UNESTABLISHED",
    "TARGET_GEOMETRY_UNESTABLISHED",
    "TARGET_INSTRUMENT_FILTER",
})


def _has_established_tp1(card: Mapping | None) -> bool:
    if not isinstance(card, Mapping):
        return False
    plan = card.get("plan")
    if not isinstance(plan, Mapping):
        return False
    for row in plan.get("targets") or ():
        if isinstance(row, Mapping) and row.get("label") == "TP1" and row.get("price") is not None:
            price = _dec_or_none(row.get("price"))
            if price is not None and price > 0:
                return True
    return False


def _valid_pre_trigger_watch_geometry(card: Mapping) -> bool:
    """Return True iff `card` is a structurally valid pre-trigger WATCH preview with zero vetoes.

    Aligned with frozen B2 `engine_v1.preview()` / `strategy_v1.setup_candidates()` semantics:
    - Requires explicit preview schema (`B2_MARKET_PLAN_PREVIEW_V1`); rejects `B2_MARKET_PLAN_V1`
      and any missing or unknown `plan.schema`.
    - Fails closed on obstacle provenance: requires non-missing, canonically identical
      `plan.obstacles` and `episode.obstacles` with a known, positive `obstacles.first.price`.
    - Validates directional room strictly beyond the preview entry band (`obs_price > entry_high`
      for LONG; `obs_price < entry_low` for SHORT) and beyond `confirmation_line` (and trigger
      hurdle `confirmation_line +/- confirmation_buffer` when present).
    """
    if card.get("market_status") != "WATCH":
        return False
    if card.get("trigger") is not None:
        return False
    episode_state = card.get("episode_state")
    if episode_state is not None and episode_state not in ("CANDIDATE", "WATCH"):
        return False
    episode = card.get("episode")
    if not isinstance(episode, Mapping):
        return False
    if episode.get("state") is not None and episode.get("state") not in ("CANDIDATE", "WATCH"):
        return False
    if episode.get("schema") is not None and episode.get("schema") != "B2_SIGNAL_EPISODE_V1":
        return False

    plan = card.get("plan")
    if not isinstance(plan, Mapping):
        return False
    if plan.get("schema") not in _PRE_TRIGGER_PREVIEW_PLAN_SCHEMAS:
        return False
    if plan.get("reference_depth_sufficient") is False:
        return False
    if _has_established_tp1(card):
        return False

    raw_reasons = card.get("reasons")
    if raw_reasons is None:
        card_reasons: tuple[str, ...] = ()
    elif isinstance(raw_reasons, (list, tuple)) and all(type(item) is str for item in raw_reasons):
        card_reasons = tuple(raw_reasons)
    else:
        return False
    if any(reason not in _PRE_TRIGGER_CARD_REASONS for reason in card_reasons):
        return False

    raw_targets = plan.get("targets")
    if not isinstance(raw_targets, (list, tuple)) or not raw_targets:
        return False
    tp1_count = 0
    for row in raw_targets:
        if not isinstance(row, Mapping):
            return False
        reason = row.get("reason")
        if reason in _ECONOMIC_OR_OBSTACLE_TARGET_VETOES:
            return False
        price = row.get("price")
        if price is None:
            if row.get("status") != "UNESTABLISHED" or reason not in _PRE_TRIGGER_TARGET_REASONS:
                return False
        if row.get("label") == "TP1":
            tp1_count += 1
            if price is not None or row.get("status") != "UNESTABLISHED" or reason not in _PRE_TRIGGER_TARGET_REASONS:
                return False
    if tp1_count != 1:
        return False

    plan_dir = plan.get("direction")
    ep_dir = episode.get("direction")
    if plan_dir is not None and ep_dir is not None and plan_dir != ep_dir:
        return False
    direction = plan_dir or ep_dir
    if direction not in ("LONG", "SHORT"):
        return False
    ep_sign = episode.get("sign")
    if ep_sign is not None:
        expected_sign = 1 if direction == "LONG" else -1
        if type(ep_sign) is not int or ep_sign != expected_sign:
            return False

    entry_low = _dec_or_none(plan.get("entry_low"))
    entry_high = _dec_or_none(plan.get("entry_high"))
    if entry_low is None or entry_low <= 0 or entry_high is None or entry_high <= 0:
        return False
    if entry_low > entry_high:
        return False
    entry_fill = _dec_or_none(plan.get("entry_fill")) if plan.get("entry_fill") is not None else None
    if plan.get("entry_fill") is not None:
        if entry_fill is None or entry_fill <= 0 or not entry_low <= entry_fill <= entry_high:
            return False
    entry_ref = entry_fill if entry_fill is not None else (entry_low + entry_high) / Decimal(2)

    hard_stop = _dec_or_none(plan.get("hard_stop"))
    if hard_stop is None or hard_stop <= 0:
        return False
    if direction == "LONG":
        if not hard_stop < entry_low:
            return False
    else:
        if not hard_stop > entry_high:
            return False

    if plan.get("invalidation_price") is not None:
        inv_price = _dec_or_none(plan.get("invalidation_price"))
        if inv_price is None or inv_price <= 0:
            return False
        if direction == "LONG" and not inv_price < entry_ref:
            return False
        if direction == "SHORT" and not inv_price > entry_ref:
            return False
    if episode.get("structural_invalidation") is not None:
        struct_inv = _dec_or_none(episode.get("structural_invalidation"))
        if struct_inv is None or struct_inv <= 0:
            return False
        if direction == "LONG" and not struct_inv < entry_ref:
            return False
        if direction == "SHORT" and not struct_inv > entry_ref:
            return False

    if plan.get("unit_stop_loss_usdt") is not None:
        unit_stop = _dec_or_none(plan.get("unit_stop_loss_usdt"))
        if unit_stop is None or unit_stop <= 0:
            return False

    if plan.get("first_obstacle_after_cost_r") is not None:
        obs_r = _dec_or_none(plan.get("first_obstacle_after_cost_r"))
        if obs_r is None or obs_r <= 0:
            return False
    if plan.get("remaining_to_first_obstacle_usdt_per_base") is not None:
        rem_obs = _dec_or_none(plan.get("remaining_to_first_obstacle_usdt_per_base"))
        if rem_obs is None or rem_obs <= 0:
            return False

    plan_obstacles = plan.get("obstacles")
    ep_obstacles = episode.get("obstacles")
    if not isinstance(plan_obstacles, Mapping) or not isinstance(ep_obstacles, Mapping):
        return False
    try:
        if encode(plan_obstacles) != encode(ep_obstacles):
            return False
    except (TypeError, ValueError):
        return False

    first_obs = plan_obstacles.get("first")
    if not isinstance(first_obs, Mapping):
        return False
    obs_price = _dec_or_none(first_obs.get("price"))
    if obs_price is None or obs_price <= 0:
        return False
    obs_frame = first_obs.get("frame")
    if obs_frame is not None:
        if obs_frame not in _OBSTACLE_FRAMES:
            return False
        if obs_frame in plan_obstacles:
            frame_obs = plan_obstacles.get(obs_frame)
            if not isinstance(frame_obs, Mapping) or _dec_or_none(frame_obs.get("price")) != obs_price:
                return False
    for frame_key in _OBSTACLE_FRAMES:
        frame_row = plan_obstacles.get(frame_key)
        if frame_row is None:
            continue
        if not isinstance(frame_row, Mapping):
            return False
        frame_price = _dec_or_none(frame_row.get("price"))
        if frame_price is None or frame_price <= 0:
            return False
        if direction == "LONG" and frame_price < obs_price:
            return False
        if direction == "SHORT" and frame_price > obs_price:
            return False

    if direction == "LONG":
        if not obs_price > entry_high:
            return False
    else:
        if not obs_price < entry_low:
            return False

    if episode.get("confirmation_line") is not None:
        conf_line = _dec_or_none(episode.get("confirmation_line"))
        if conf_line is None or conf_line <= 0:
            return False
        if direction == "LONG" and not (hard_stop < conf_line < obs_price):
            return False
        if direction == "SHORT" and not (obs_price < conf_line < hard_stop):
            return False
        if episode.get("confirmation_buffer") is not None:
            conf_buf = _dec_or_none(episode.get("confirmation_buffer"))
            if conf_buf is None or conf_buf <= 0:
                return False
            if direction == "LONG" and not obs_price > conf_line + conf_buf:
                return False
            if direction == "SHORT" and not obs_price < conf_line - conf_buf:
                return False
    return True


def is_watch_advisory_eligible_assessment(
    assessment: OpportunityAssessmentV1,
    *,
    event: CandidateEventV1 | None = None,
    card: Mapping | None = None,
) -> bool:
    """Allow PRE_TRIGGER_FAST_ELIGIBLE advisory ONLY for structurally valid pre-trigger WATCH cards.

    Admits WATCH cards solely when target absence is attributable to PENDING_CONFIRMED_FEASIBILITY
    (or an equivalent pending-trigger condition) with zero independent economic, obstacle, risk,
    liquidity, or data-quality vetoes. Economically broken WATCH cards (including
    TARGET_BEYOND_FIRST_OBSTACLE, FIRST_OBSTACLE_ROOM_INSUFFICIENT, and
    TP1_AFTER_COST_R_INSUFFICIENT) and contradictory structural geometry fail closed as
    POLICY_INELIGIBLE. Never mutates OpportunityAssessmentV1.admitted (which stays False for
    sizing/execution) and never admits EXECUTABLE/NO_SETUP/INVALID cards.
    """
    if type(assessment) is not OpportunityAssessmentV1 or assessment.admitted:
        return False
    if assessment.market_status != "WATCH":
        return False
    if assessment.rank is not None or assessment.rr_net_of_cost is not None:
        return False
    if event is not None and event.market_status != "WATCH":
        return False
    if assessment.admission_reasons != ("MISSING_DEFENSIBLE_TARGET",):
        return False
    if not isinstance(card, Mapping):
        return False
    return _valid_pre_trigger_watch_geometry(card)


def route_advisory_tier(
    event: CandidateEventV1,
    *,
    card: Mapping | None = None,
    assessment: OpportunityAssessmentV1 | None = None,
    positions: Sequence[PositionSnapshotV1] = (),
    critical_alert: bool = False,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
) -> tuple[RoutingTier, tuple[str, ...]]:
    """Adaptive tier routing: ZERO (no LLM), FAST (standard), STRONG (conflict/cluster/priority)."""
    try:
        require_advisory_metadata_binding(
            advisory_metadata,
            card=card,
            event=event,
            now_ms=now_ms,
            expected_policy_version=expected_policy_version,
        )
    except ValueError as exc:
        if str(exc) == "INVALID_ADVISORY_METADATA":
            raise
        return "ZERO", (str(exc),)
    if critical_alert:
        return "ZERO", ("CRITICAL_DETERMINISTIC_BYPASS",)
    if event.market_status == "INVALID":
        return "ZERO", ("INELIGIBLE_INVALID_STATUS",)
    if event.market_status == "NO_SETUP" and event.event_type not in ("REGIME_SHIFT", "LIQUIDITY_SHIFT"):
        return "ZERO", ("ROUTINE_NO_SETUP",)
    if assessment is not None and not assessment.admitted:
        if is_watch_advisory_eligible_assessment(assessment, event=event, card=card):
            return "FAST", (WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE,)
        if assessment.market_status == "WATCH":
            return "ZERO", (WATCH_ADVISORY_POLICY_INELIGIBLE,)
        return "ZERO", ("TRIAGE_NOT_ADMITTED",)

    strong_reasons: list[str] = []
    if advisory_metadata is not None and OPPOSING_HORIZON_CONFLICT in advisory_metadata.conflict_tags:
        strong_reasons.append(OPPOSING_HORIZON_CONFLICT)
    direction = None
    if isinstance(card, Mapping):
        plan = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
        episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
        direction = plan.get("direction") or episode.get("direction")

    # Conflicting 1D vs 4H regime or regime opposing setup direction
    if event.radar.regime and "|" in event.radar.regime:
        d1_raw, h4_raw = event.radar.regime.split("|", 1)
        d1 = d1_raw.removeprefix("1D_")
        h4 = h4_raw.removeprefix("4H_")
        if (d1 == "UP" and h4 == "DOWN") or (d1 == "DOWN" and h4 == "UP"):
            strong_reasons.append("CONFLICTING_REGIME")
        elif direction == "LONG" and (d1 == "DOWN" or h4 == "DOWN"):
            strong_reasons.append("REGIME_OPPOSES_DIRECTION")
        elif direction == "SHORT" and (d1 == "UP" or h4 == "UP"):
            strong_reasons.append("REGIME_OPPOSES_DIRECTION")

    # Conflicting orderflow / liquidity sweep
    if direction in ("LONG", "SHORT") and event.radar.liquidity_sweep in ("LONG", "SHORT"):
        if event.radar.liquidity_sweep != direction:
            strong_reasons.append("CONFLICTING_ORDERFLOW_SWEEP")

    # Multi-symbol cluster or existing position overlap
    active_positions = [p for p in positions if Decimal(p.position_qty) != 0]
    if len(active_positions) >= 2:
        strong_reasons.append("MULTI_SYMBOL_CLUSTER")
    elif any(p.symbol == event.symbol for p in active_positions):
        strong_reasons.append("EXISTING_SYMBOL_EXPOSURE")

    # High-priority executable opportunity
    if event.market_status == "EXECUTABLE" and assessment is not None and assessment.rank == 1:
        strong_reasons.append("HIGH_PRIORITY_RANK_1")

    if strong_reasons:
        return "STRONG", tuple(strong_reasons)
    return "FAST", ("STANDARD_ADMITTED_OPPORTUNITY",)


def build_authoritative_numbers(
    event: CandidateEventV1,
    *,
    card: Mapping | None = None,
    assessment: OpportunityAssessmentV1 | None = None,
    account_risk: AccountRiskSnapshotV1 | None = None,
    positions: Sequence[PositionSnapshotV1] = (),
    open_orders: Sequence[OpenOrderSnapshotV1] = (),
    sizing: PositionSizingV1 | None = None,
    risk_policy: OwnerRiskPolicy | None = None,
    atr_4h: Decimal | str | None = None,
    market_context: Mapping | None = None,
) -> dict[str, Decimal]:
    """Build deterministic authoritative numeric registry bound to Core/Account/Sizing facts."""
    registry: dict[str, Decimal] = {}

    def put(name: str, raw: object) -> None:
        d = _dec_or_none(raw)
        if d is not None:
            if name in registry:
                raise ValueError("ADVISORY_V2_DUPLICATE_NUMBER_FIELD")
            registry[name] = d

    put("bid_price", event.market.bid_price)
    put("ask_price", event.market.ask_price)
    put("mark_price", event.market.mark_price)

    if isinstance(card, Mapping):
        plan = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
        for key in ("entry_low", "entry_high", "entry_fill", "hard_stop", "invalidation_price",
                    "unit_stop_loss_usdt", "first_obstacle_after_cost_r"):
            put(key, plan.get(key))
        for target in plan.get("targets") or ():
            if isinstance(target, Mapping) and target.get("label") in ("TP1", "TP2", "TP3"):
                label = target["label"].lower()
                put(label, target.get("price"))
                put(f"{label}_net_r", target.get("net_r"))
        card_ctx = card.get("card_context") if isinstance(card.get("card_context"), Mapping) else {}
        mark_vals = (card_ctx.get("mark") or {}).get("values") if isinstance(card_ctx.get("mark"), Mapping) else {}
        if isinstance(mark_vals, Mapping):
            put("funding_rate", mark_vals.get("lastFundingRate"))

    ext_atr_4h = extract_verified_atr(market_context, frame="4h")
    ext_atr_1h = extract_verified_atr(market_context, frame="1h")
    effective_atr_4h = atr_4h if atr_4h is not None else (ext_atr_4h["value"] if ext_atr_4h is not None else None)
    if effective_atr_4h is not None:
        atr_dec = _dec_or_none(effective_atr_4h)
        if atr_dec is not None and atr_dec > 0:
            put("atr_4h", atr_dec)
    if ext_atr_1h is not None:
        atr1_dec = _dec_or_none(ext_atr_1h["value"])
        if atr1_dec is not None and atr1_dec > 0:
            put("atr_1h", atr1_dec)

    if type(risk_policy) is OwnerRiskPolicy:
        put("policy.fee_bps", risk_policy.fee_bps)
        put("policy.slippage_bps", risk_policy.slippage_bps)
        put("policy.max_leverage_cap", risk_policy.max_leverage_cap)

    if assessment is not None:
        put("rr_net_of_cost", assessment.rr_net_of_cost)
        put("soft_score", assessment.soft_score)
        if assessment.rank is not None:
            put("rank", assessment.rank)

    if account_risk is not None and account_risk.freshness == "FRESH":
        for key in ("total_equity_usdt", "available_margin_usdt", "initial_margin_usdt",
                    "gross_exposure_usdt", "net_exposure_usdt", "effective_leverage", "open_position_count"):
            put(key, getattr(account_risk, key))

    for pos in positions:
        prefix = f"pos.{pos.symbol}.{pos.side}"
        put(f"{prefix}.position_qty", pos.position_qty)
        put(f"{prefix}.entry_price", pos.entry_price)
        put(f"{prefix}.mark_price", pos.mark_price)
        put(f"{prefix}.notional_usdt", pos.notional_usdt)
        put(f"{prefix}.unrealized_pnl_usdt", pos.unrealized_pnl_usdt)
        put(f"{prefix}.liquidation_price", pos.liquidation_price)

    for order in open_orders:
        if not _safe_order_reference(order.order_id):
            continue
        prefix = f"order.{order.category}.{order.order_id}"
        put(f"{prefix}.price", order.price)
        put(f"{prefix}.stop_price", order.stop_price)
        put(f"{prefix}.orig_qty", order.orig_qty)
        put(f"{prefix}.executed_qty", order.executed_qty)
        put(f"{prefix}.remaining_qty", order.remaining_qty)

    if type(sizing) is PositionSizingV1 and sizing.status == "OK":
        for key in ("quantity", "notional_usdt", "actual_risk_usdt", "effective_risk_budget_usdt",
                    "per_trade_budget_usdt", "existing_portfolio_risk_usdt",
                    "remaining_portfolio_risk_budget_usdt", "correlated_cluster_budget_usdt",
                    "estimated_margin_usdt", "post_trade_leverage"):
            put(f"sizing.{key}", getattr(sizing, key))

    return registry


CORE_CAUSAL_CONTEXT_INTERFACE_PROPOSAL = {
    "schema": "QUANT_CORE_CAUSAL_CONTEXT_PROPOSAL_V1",
    "status": "PROPOSED_NOT_IMPLEMENTED_IN_CORE",
    "missing_fields": (
        {
            "field": "envelope.extensions.atr_v1",
            "expected_values": ("atr_4h", "atr_1h", "unit", "event_ms", "available_ms", "source_sha"),
            "current_state": "EXPORTED_VIA_QUANT_CAUSAL_ATR_EXT_V1_OPTIONAL_EXTENSION",
            "bridge_behavior": "READ_VERIFIED_OR_UNAVAILABLE_NEVER_FABRICATED",
        },
        {
            "field": "horizon_candidate.exit_fractions_and_trailing_rule",
            "expected_values": ("exit_fractions", "trailing_rule"),
            "current_state": "NOT_EMITTED_BY_MULTI_HORIZON_CANDIDATE_V1",
            "bridge_behavior": "UNAVAILABLE_NEVER_FABRICATED",
        },
    ),
}

CORE_CAUSAL_ATR_EXTENSION_CONTRACT_V1 = {
    "schema": "QUANT_CAUSAL_ATR_EXT_V1",
    "status": "IMPLEMENTED_OPTIONAL_SIDECAR_EXTENSION_V1",
    "frames": ("1h", "4h"),
    "period": 14,
    "unit": "QUOTE_PRICE_USDT",
    "preserves_market_context_v1_blocks": 9,
}


def _safe_age_ms(obs: object) -> int | None:
    if isinstance(obs, Mapping):
        ms = obs.get("age_ms")
        if type(ms) is int and 0 <= ms < 2**63:
            return ms
    return None


def _exact_num_str(raw: object) -> str | None:
    d = _dec_or_none(raw)
    if d is None:
        return None
    return raw if type(raw) is str else format(d, "f")


def build_causal_advisory_context(
    event: CandidateEventV1,
    *,
    card: Mapping | None = None,
    market_context: Mapping | None = None,
    risk_policy: OwnerRiskPolicy | None = None,
    atr_4h: Decimal | str | None = None,
) -> dict:
    """Build allowlisted causal context (ATR, trigger geometry, fees/funding/quote provenance).

    Uses only verified available fields; unavailable values remain explicit None/UNAVAILABLE,
    never fabricated, and zero raw account IDs or untrusted free-text are serialized.
    """
    plan = card.get("plan") if isinstance(card, Mapping) and isinstance(card.get("plan"), Mapping) else {}
    episode = card.get("episode") if isinstance(card, Mapping) and isinstance(card.get("episode"), Mapping) else {}
    trigger = card.get("trigger") if isinstance(card, Mapping) and isinstance(card.get("trigger"), Mapping) else {}
    card_ctx = card.get("card_context") if isinstance(card, Mapping) and isinstance(card.get("card_context"), Mapping) else {}
    receipt = card.get("evaluation_receipt") if isinstance(card, Mapping) and isinstance(card.get("evaluation_receipt"), Mapping) else {}
    features_view = card.get("features_view") if isinstance(card, Mapping) and isinstance(card.get("features_view"), Mapping) else {}

    ctx = market_context.get("context") if isinstance(market_context, Mapping) and isinstance(market_context.get("context"), Mapping) else None
    ctx_features = ctx.get("features") if isinstance(ctx, Mapping) and isinstance(ctx.get("features"), Mapping) else {}

    direction = plan.get("direction") or episode.get("direction")
    direction = direction if direction in ("LONG", "SHORT") else None

    targets = []
    for row in plan.get("targets") or ():
        if not isinstance(row, Mapping):
            continue
        label = row.get("label")
        if label not in ("TP1", "TP2", "TP3"):
            continue
        targets.append({
            "label": label,
            "price": _exact_num_str(row.get("price")),
            "net_r": _exact_num_str(row.get("net_r")),
            "exit_fraction": _exact_num_str(row.get("exit_fraction", row.get("weight"))),
        })

    obstacles_raw = plan.get("obstacles") if isinstance(plan.get("obstacles"), Mapping) else {}
    first_obs = obstacles_raw.get("first") if isinstance(obstacles_raw.get("first"), Mapping) else {}
    first_frame = first_obs.get("frame") if first_obs.get("frame") in ("5m", "15m", "1h", "4h", "1d") else None

    trigger_end_ms = trigger.get("end_ms") if type(trigger.get("end_ms")) is int and trigger.get("end_ms") > 0 else None
    trigger_geometry = {
        "direction": direction,
        "entry_low": _exact_num_str(plan.get("entry_low")),
        "entry_high": _exact_num_str(plan.get("entry_high")),
        "entry_fill": _exact_num_str(plan.get("entry_fill")),
        "hard_stop": _exact_num_str(plan.get("hard_stop")),
        "invalidation_price": _exact_num_str(plan.get("invalidation_price")),
        "unit_stop_loss_usdt": _exact_num_str(plan.get("unit_stop_loss_usdt")),
        "targets": targets,
        "first_obstacle_price": _exact_num_str(first_obs.get("price")),
        "first_obstacle_frame": first_frame,
        "first_obstacle_after_cost_r": _exact_num_str(plan.get("first_obstacle_after_cost_r")),
        "trigger_confirmed": bool(trigger),
        "trigger_end_ms": trigger_end_ms,
    }

    # ATR: strictly from explicit verified fields or QUANT_CAUSAL_ATR_EXT_V1; never fabricated
    ext_atr_4h = extract_verified_atr(market_context, frame="4h")
    ext_atr_1h = extract_verified_atr(market_context, frame="1h")
    atr_raw = atr_4h
    atr_source = "EXPLICIT_VERIFIED_INPUT" if atr_raw is not None else "UNAVAILABLE"
    atr_unit = "QUOTE_PRICE_USDT" if atr_raw is not None else None
    atr_event_ms = None
    atr_available_ms = None
    atr_source_sha = None
    atr_lane = None
    if atr_raw is None and ext_atr_4h is not None:
        atr_raw = ext_atr_4h["value"]
        atr_source = "RADAR_V2_ATR_EXT_V1"
        atr_unit = ext_atr_4h["unit"]
        atr_event_ms = ext_atr_4h["event_ms"]
        atr_available_ms = ext_atr_4h["available_ms"]
        atr_source_sha = ext_atr_4h["source_sha"]
        atr_lane = f"{ext_atr_4h['namespace']}/{ext_atr_4h['basis']}"
    if atr_raw is None:
        atr_blk = ctx_features.get("atr") if isinstance(ctx_features.get("atr"), Mapping) else None
        if atr_blk and atr_blk.get("status") == "OK":
            atr_raw = (atr_blk.get("values") or {}).get("atr_4h")
            if atr_raw is not None:
                atr_source = "RADAR_V2_FEATURE"
                atr_unit = "QUOTE_PRICE_USDT"
    if atr_raw is None and features_view.get("atr_4h") is not None:
        atr_raw = features_view.get("atr_4h")
        atr_source = "CARD_FEATURES_VIEW"
        atr_unit = "QUOTE_PRICE_USDT"
    if atr_raw is None and plan.get("atr_4h") is not None:
        atr_raw = plan.get("atr_4h")
        atr_source = "CARD_PLAN"
        atr_unit = "QUOTE_PRICE_USDT"
    atr_dec = _dec_or_none(atr_raw)
    atr_valid = atr_dec is not None and atr_dec > 0
    atr_1h_val = ext_atr_1h["value"] if ext_atr_1h is not None else None
    has_atr_ext = (
        isinstance(market_context, Mapping)
        and isinstance(market_context.get("context_extensions"), Mapping)
        and "atr_v1" in market_context["context_extensions"]
    )
    atr_context = {
        "status": "AVAILABLE" if (atr_valid or atr_1h_val is not None) else "UNAVAILABLE",
        "source": atr_source if atr_valid else ("RADAR_V2_ATR_EXT_V1" if atr_1h_val is not None else "UNAVAILABLE"),
        "unit": atr_unit if atr_valid else (ext_atr_1h["unit"] if ext_atr_1h is not None else None),
        "atr_4h": _exact_num_str(atr_raw) if atr_valid else None,
        "atr_1h": atr_1h_val,
        "event_ms": atr_event_ms if atr_valid else (ext_atr_1h["event_ms"] if ext_atr_1h is not None else None),
        "available_ms": atr_available_ms if atr_valid else (ext_atr_1h["available_ms"] if ext_atr_1h is not None else None),
        "source_sha": atr_source_sha if atr_valid else (ext_atr_1h["source_sha"] if ext_atr_1h is not None else None),
        "lane": atr_lane if atr_valid else (f"{ext_atr_1h['namespace']}/{ext_atr_1h['basis']}" if ext_atr_1h is not None else None),
        "core_interface_gap": (
            None
            if (atr_valid or atr_1h_val is not None)
            else ("CORE_ATR_UNAVAILABLE" if has_atr_ext else "CORE_ATR_EXPORT_PROPOSED")
        ),
    }

    # Fees / slippage assumptions
    fee_bps = None
    slippage_bps = None
    fee_source = "UNAVAILABLE"
    if type(risk_policy) is OwnerRiskPolicy:
        fee_bps = format(risk_policy.fee_bps, "f")
        slippage_bps = format(risk_policy.slippage_bps, "f")
        fee_source = f"OWNER_RISK_POLICY:{risk_policy.risk_profile}"
    elif plan.get("fee_rate_each_side") is not None:
        fee_dec = _dec_or_none(plan.get("fee_rate_each_side"))
        if fee_dec is not None and fee_dec >= 0:
            fee_bps = format((fee_dec * Decimal(10_000)).normalize(), "f")
            fee_source = "CARD_PLAN"
    fees_context = {
        "source": fee_source,
        "fee_bps": fee_bps,
        "slippage_bps": slippage_bps,
    }

    # Funding provenance
    funding_blk = ctx_features.get("funding") if isinstance(ctx_features.get("funding"), Mapping) else None
    mark_obs = card_ctx.get("mark") if isinstance(card_ctx.get("mark"), Mapping) else {}
    mark_vals = mark_obs.get("values") if isinstance(mark_obs.get("values"), Mapping) else {}
    if funding_blk and funding_blk.get("status") == "OK":
        funding_context = {
            "status": "OK",
            "provenance": "RADAR_V2_SETTLED",
            "rate": _exact_num_str((funding_blk.get("values") or {}).get("rate")),
            "event_ms": funding_blk.get("event_ms") if type(funding_blk.get("event_ms")) is int else None,
            "age_ms": (funding_blk.get("values") or {}).get("age_ms")
            if type((funding_blk.get("values") or {}).get("age_ms")) is int else None,
        }
    elif _dec_or_none(mark_vals.get("lastFundingRate")) is not None:
        funding_context = {
            "status": "OK",
            "provenance": "CARD_MARK_SNAPSHOT",
            "rate": _exact_num_str(mark_vals.get("lastFundingRate")),
            "event_ms": None,
            "age_ms": _safe_age_ms(mark_obs),
        }
    else:
        funding_context = {
            "status": "UNAVAILABLE",
            "provenance": "UNAVAILABLE",
            "rate": None,
            "event_ms": None,
            "age_ms": None,
        }

    # Quote & publication provenance
    quote_obs = card_ctx.get("quote") if isinstance(card_ctx.get("quote"), Mapping) else {}
    depth_obs = card_ctx.get("depth") if isinstance(card_ctx.get("depth"), Mapping) else {}
    origin = receipt.get("source_origin") if receipt.get("source_origin") in (
        "PERSONAL_TRANSPORT_V3", "FIXTURE", "LOOPBACK",
    ) else None
    quote_provenance = {
        "source_origin": origin,
        "source_lane": event.source_lane,
        "source_publication_sha256": event.source_publication_sha256,
        "bar_cutoff_utc": event.market.bar_cutoff_utc,
        "source_published_utc": event.market.source_published_utc,
        "quote_age_ms": _safe_age_ms(quote_obs),
        "mark_age_ms": _safe_age_ms(mark_obs),
        "depth_age_ms": _safe_age_ms(depth_obs),
        "radar_context_status": ctx.get("context_status") if isinstance(ctx, Mapping) and ctx.get("context_status") in ("OK", "PARTIAL", "UNAVAILABLE") else None,
        "radar_basis": ctx.get("basis") if isinstance(ctx, Mapping) and ctx.get("basis") in ("DURABLE_PUBLICATION", "SYNTHETIC") else None,
    }

    return {
        "trigger_geometry": trigger_geometry,
        "atr": atr_context,
        "fees_and_costs": fees_context,
        "funding_provenance": funding_context,
        "quote_provenance": quote_provenance,
    }


def advisory_prompt_v2(
    event: CandidateEventV1,
    account: AccountContextV1,
    *,
    tier: RoutingTier,
    card: Mapping | None = None,
    market_context: Mapping | None = None,
    assessment: OpportunityAssessmentV1 | None = None,
    account_risk: AccountRiskSnapshotV1 | None = None,
    positions: Sequence[PositionSnapshotV1] = (),
    open_orders: Sequence[OpenOrderSnapshotV1] = (),
    sizing: PositionSizingV1 | None = None,
    journal_notes: Sequence[str] = (),
    public_only: bool = False,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
    risk_policy: OwnerRiskPolicy | None = None,
    atr_4h: Decimal | str | None = None,
) -> bytes:
    """Project only typed business facts. Never serialize raw Card A or its sidecar."""
    if (type(event) is not CandidateEventV1 or type(account) is not AccountContextV1 or tier not in ROUTING_TIERS
            or (assessment is not None and type(assessment) is not OpportunityAssessmentV1)
            or (account_risk is not None and type(account_risk) is not AccountRiskSnapshotV1)
            or any(type(row) is not PositionSnapshotV1 for row in positions)
            or any(type(row) is not OpenOrderSnapshotV1 for row in open_orders)
            or (sizing is not None and type(sizing) is not PositionSizingV1)
            or (risk_policy is not None and type(risk_policy) is not OwnerRiskPolicy)
            or (advisory_metadata is not None and type(advisory_metadata) is not AdvisoryMetadataV1)):
        raise ValueError("ADVISORY_CONTEXT_INVALID")
    require_advisory_metadata_binding(
        advisory_metadata,
        card=card,
        event=event,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
    )
    auth_nums = build_authoritative_numbers(
        event, card=card, assessment=assessment, account_risk=account_risk,
        positions=positions, open_orders=open_orders, sizing=sizing,
        risk_policy=risk_policy, atr_4h=atr_4h, market_context=market_context,
    )
    causal_context = build_causal_advisory_context(
        event, card=card, market_context=market_context, risk_policy=risk_policy, atr_4h=atr_4h,
    )
    raw_plan = card.get("plan") if isinstance(card, Mapping) else None
    direction = raw_plan.get("direction") if isinstance(raw_plan, Mapping) else None
    instruction = (
        "Return one JSON object with event_id, core_market_status, grounded_thesis, contradictory_evidence, "
        "uncertainty_notes, failure_scenarios, conditional_playbook, referenced_numbers, evidence_refs. "
        "Prose must omit numbers, trading commands, status upgrades and private data. "
        "Copy applicable evidence_refs and exact referenced_numbers from the supplied sources. "
        "Core market_status is authoritative."
        + (" STRONG requires contradictory evidence and failure scenarios." if tier == "STRONG" else "")
    )
    if advisory_metadata is not None:
        instruction += (
            " Never override eligibility or risk vetoes, never upgrade qualification status, "
            "and never fabricate win probabilities or confidence scores."
        )
    payload = {
        "schema": ADVISORY_V2_SCHEMA,
        "routing_tier": tier,
        "instruction": instruction,
        "evidence_refs": [asdict(ref) for ref in _source_references(event)],
        "event": event.to_json_object() | {"strategy": None if public_only else redact_untrusted_text(event.strategy)},
        "card": {"direction": direction if direction in ("LONG", "SHORT") else None},
        # The event's typed Radar snapshot is already bound to the sidecar.
        "market_context": asdict(event.radar) if market_context is not None else None,
        "assessment": (
            {"admitted": assessment.admitted, "rank": assessment.rank, "soft_score": assessment.soft_score,
             "rr_net_of_cost": assessment.rr_net_of_cost} if assessment is not None else None
        ),
        "account_context": (
            account.to_json_object() if account.status == "FRESH"
            else {"status": account.status, "as_of_utc": account.as_of_utc}
        ),
        "account_risk": asdict(account_risk) if account_risk is not None else None,
        "positions": [asdict(pos) for pos in positions],
        "open_orders": [
            order.to_json_object() | {
                "order_type": redact_untrusted_text(order.order_type),
                "status": redact_untrusted_text(order.status),
            }
            for order in open_orders if _safe_order_reference(order.order_id)
        ],
        "sizing": (
            {
                "status": sizing.status if sizing.status in ("OK", "SIZING_UNAVAILABLE") else None,
                "risk_profile": sizing.risk_profile,
                **{key.removeprefix("sizing."): format(value, "f") for key, value in auth_nums.items()
                   if key.startswith("sizing.")},
            }
            if sizing is not None else None
        ),
        "journal_notes": [
            redact_untrusted_text(normalize("NFKC", note)) for note in journal_notes[:8]
            if type(note) is str and len(note) <= 2000
        ],
        "causal_context": causal_context,
        "authoritative_numbers": {k: format(v, "f") for k, v in sorted(auth_nums.items())},
    }
    if advisory_metadata is not None:
        payload["advisory_metadata"] = {
            "candidate_id": advisory_metadata.candidate_id,
            "episode_id": advisory_metadata.episode_id,
            "strategy_id": advisory_metadata.strategy_id,
            "strategy_version": advisory_metadata.strategy_version,
            "source_publication_sha256": advisory_metadata.source_publication_sha256,
            "policy_version": advisory_metadata.policy_version,
            "binding_sha256": advisory_metadata.binding_sha256,
            "conditional_direction": advisory_metadata.conditional_direction,
            "conditional_entry": advisory_metadata.conditional_entry,
            "conditional_stop": advisory_metadata.conditional_stop,
            "conditional_targets": advisory_metadata.conditional_targets,
            "horizon_lane": advisory_metadata.horizon_lane,
            "advisory_eligibility": advisory_metadata.advisory_eligibility,
            "economic_status": advisory_metadata.economic_status,
            "risk_profile": advisory_metadata.risk_profile,
            "conflict_tags": list(advisory_metadata.conflict_tags),
            "conflicting_opportunity_ids": list(advisory_metadata.conflicting_opportunity_ids),
            "legacy_governance_ceiling": advisory_metadata.legacy_governance_ceiling,
        }
    return encode(payload).encode("utf-8")


class NativeHermesAdvisoryBackend:
    """Bind a single-turn native Hermes invocation supplied by its authorized host.

    The host owns the provider session, permissions and budget. This adapter
    neither starts an agent loop nor initializes a service or credentials.
    """

    def __init__(self, invoke, *, public_only=False):
        self._invoke = invoke
        self.public_only = public_only
        self.input_overhead = getattr(invoke, "input_overhead", 0)

    def generate(self, prompt: bytes, *, model_requested: str, max_input_tokens: int,
                 max_output_tokens: int, timeout_ms: int) -> BackendReply:
        if (type(prompt) is not bytes or type(max_input_tokens) is not int or max_input_tokens <= 0
                or type(self.input_overhead) is not int or self.input_overhead < 0
                or estimate_tokens(prompt) + self.input_overhead > max_input_tokens):
            raise ValueError("ADVISORY_NATIVE_INPUT_BUDGET")
        wire_byte_cap = max(max_input_tokens, min(32_768, max_input_tokens * 3))
        return self._invoke(
            prompt, model_requested=model_requested, max_input_tokens=wire_byte_cap,
            max_output_tokens=max_output_tokens, timeout_ms=timeout_ms,
        )


class FixtureAdvisoryV2Backend:
    """Offline deterministic open-language V2 backend implementing AdvisoryBackend protocol."""

    def __init__(self, *, model_executed: str | None = FIXTURE_MODEL):
        self.model_executed = model_executed

    def generate(self, prompt: bytes, *, model_requested: str, max_input_tokens: int,
                 max_output_tokens: int, timeout_ms: int) -> BackendReply:
        req = json.loads(prompt)
        event = req["event"]
        tier = req["routing_tier"]
        status = event["market_status"]
        symbol = event["symbol"]
        auth = req.get("authoritative_numbers") or {}
        refs = []
        for preferred in ("mark_price", "hard_stop", "tp1", "rr_net_of_cost", "sizing.quantity",
                          "total_equity_usdt", "effective_leverage"):
            if preferred in auth:
                refs.append({"field": preferred, "value": auth[preferred]})

        thesis = f"Core reports {symbol} as {status}."
        contradictory = ["The higher timeframe regime and orderflow may oppose continuation."]
        if tier == "STRONG":
            contradictory.append("Multi-factor conflict or portfolio exposure requires heightened scrutiny before any review.")
        uncertainty = [
            f"Account snapshot is {req['account_context']['status']}; observations remain point-in-time.",
        ]
        failures = [
            "A break beyond invalidation or stale source data voids the thesis.",
        ]
        if tier == "STRONG":
            failures.append("Correlated directional drawdown across open positions can compress remaining risk budget.")
        playbook = f"Keep Core status {status} authoritative; review manual levels and exchange protection before acting."

        body = {
            "event_id": event["event_id"],
            "core_market_status": status,
            "grounded_thesis": thesis,
            "contradictory_evidence": contradictory,
            "uncertainty_notes": uncertainty,
            "failure_scenarios": failures,
            "conditional_playbook": playbook,
            "referenced_numbers": refs,
            "evidence_refs": req["evidence_refs"][:1],
        }
        return BackendReply(encode(body).encode("utf-8"), self.model_executed)


def _make_advisory_v2(
    event: CandidateEventV1,
    account: AccountContextV1,
    *,
    tier: RoutingTier,
    delivery_label: str,
    model_requested: str,
    model_executed: str,
    now_ms: int,
    grounded_thesis: str,
    contradictory_evidence: Sequence[str],
    uncertainty_notes: Sequence[str],
    failure_scenarios: Sequence[str],
    conditional_playbook: str,
    referenced_numbers: Sequence[NumericReferenceV2],
    verification_status: str,
    evidence_refs: Sequence[EvidenceReferenceV2] = (),
) -> EventAdvisoryV2:
    data = {
        "schema": ADVISORY_V2_SCHEMA,
        "event_id": event.event_id,
        "symbol": event.symbol,
        "tick_utc": event.tick_utc,
        "source_card_id": event.source_card_id,
        "source_publication_sha256": event.source_publication_sha256,
        "core_market_status": event.market_status,
        "account_context_status": account.status,
        "routing_tier": tier,
        "delivery_label": delivery_label,
        "grounded_thesis": grounded_thesis,
        "contradictory_evidence": list(contradictory_evidence),
        "uncertainty_notes": list(uncertainty_notes),
        "failure_scenarios": list(failure_scenarios),
        "conditional_playbook": conditional_playbook,
        "referenced_numbers": [ref.to_json_object() for ref in referenced_numbers],
        "model_requested": model_requested,
        "model_executed": model_executed,
        "generated_utc": utc_timestamp(now_ms),
        "verification_status": verification_status,
    }
    if evidence_refs:
        data["evidence_refs"] = [asdict(ref) for ref in evidence_refs]
    return validate_event_advisory_v2(data | {"advisory_id": _advisory_id(data)})


def fallback_advisory_v2(
    event: CandidateEventV1,
    account: AccountContextV1,
    *,
    tier: RoutingTier,
    model_requested: str,
    now_ms: int,
) -> EventAdvisoryV2:
    return _make_advisory_v2(
        event,
        account,
        tier=tier,
        delivery_label=DELIVERY_LABEL_FALLBACK,
        model_requested=model_requested,
        model_executed=UNKNOWN_MODEL,
        now_ms=now_ms,
        grounded_thesis=FALLBACK_THESIS_V2,
        contradictory_evidence=(),
        uncertainty_notes=(),
        failure_scenarios=(),
        conditional_playbook=FALLBACK_PLAYBOOK_V2,
        referenced_numbers=(),
        verification_status="REJECTED_FALLBACK",
    )


def _check_non_numeric_prose(texts: Sequence[str], symbol: str) -> None:
    # Field binding and units are carried only by structured references.
    symbol_token = re.compile(rf"(?<!\w){re.escape(symbol)}(?!\w)", re.IGNORECASE)
    for text in texts:
        normalized = symbol_token.sub("", normalize("NFKC", text))
        if (any(char.isnumeric() for char in normalized) or "%" in normalized
                or _NUMBER_WORD.search(normalized) is not None):
            raise ValueError("ADVISORY_V2_PROSE_NUMBER_UNBOUND")


def verify_advisory_v2(
    reply: BackendReply,
    event: CandidateEventV1,
    account: AccountContextV1,
    *,
    tier: RoutingTier,
    authoritative_numbers: Mapping[str, Decimal],
    model_requested: str,
    now_ms: int,
    max_output_tokens: int,
    require_evidence_refs: bool = False,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    expected_policy_version: str | None = None,
) -> EventAdvisoryV2:
    """Verify open-language EventAdvisoryV2 against authoritative Core/Account/Sizing facts."""
    require_advisory_metadata_binding(
        advisory_metadata,
        event=event,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
    )
    if type(reply) is BackendReply and not valid_provider_usage(reply):
        raise ValueError("INVALID_PROVIDER_USAGE")
    if (type(reply) is not BackendReply or type(reply.output) is not bytes
            or not 0 < len(reply.output) <= 16_384
            or not visible_reply_within_budget(reply, max_output_tokens)
            or reply.model_executed not in (None, model_requested, UNKNOWN_MODEL)):
        raise ValueError("INVALID_ADVISORY_V2_REPLY")
    try:
        output = parse_strict_json(reply.output)
    except ValueError:
        raise ValueError("ADVISORY_V2_INVALID_JSON") from None
    expected_keys = {
        "event_id", "core_market_status", "grounded_thesis", "contradictory_evidence",
        "uncertainty_notes", "failure_scenarios", "conditional_playbook", "referenced_numbers",
    }
    if type(output) is not dict or output.keys() - {"evidence_refs"} != expected_keys:
        raise ValueError("ADVISORY_V2_SCHEMA_MISMATCH")
    if require_evidence_refs and "evidence_refs" not in output:
        raise ValueError("ADVISORY_V2_SCHEMA_MISMATCH")
    if output["event_id"] != event.event_id or output["core_market_status"] != event.market_status:
        raise ValueError("ADVISORY_V2_BINDING_MISMATCH")

    evidence_refs = _parse_evidence_refs(output["evidence_refs"]) if "evidence_refs" in output else ()
    if any(ref not in _source_references(event) for ref in evidence_refs):
        raise ValueError("ADVISORY_V2_EVIDENCE_BINDING_MISMATCH")

    refs_raw = output["referenced_numbers"]
    if type(refs_raw) is not list:
        raise ValueError("ADVISORY_V2_NUMBERS_INVALID")
    refs: list[NumericReferenceV2] = []
    for item in refs_raw:
        if type(item) is not dict or item.keys() != {"field", "value"}:
            raise ValueError("ADVISORY_V2_NUMBERS_INVALID")
        ref = NumericReferenceV2(item["field"], item["value"])
        if ref.field not in authoritative_numbers:
            raise ValueError("ADVISORY_V2_UNKNOWN_NUMBER_FIELD")
        if Decimal(ref.value) != authoritative_numbers[ref.field]:
            raise ValueError("ADVISORY_V2_NUMBER_VALUE_TAMPERED")
        refs.append(NumericReferenceV2(ref.field, format(authoritative_numbers[ref.field], "f")))

    for key in ("contradictory_evidence", "uncertainty_notes", "failure_scenarios"):
        if type(output[key]) is not list:
            raise ValueError("ADVISORY_V2_LISTS_INVALID")

    all_prose = [
        output["grounded_thesis"],
        output["conditional_playbook"],
        *output["contradictory_evidence"],
        *output["uncertainty_notes"],
        *output["failure_scenarios"],
    ]
    if any(type(item) is not str for item in all_prose):
        raise ValueError("ADVISORY_V2_TEXT_INVALID")
    _check_non_numeric_prose(all_prose, event.symbol)
    if advisory_metadata is not None:
        for text in all_prose:
            normalized = normalize("NFKC", text)
            if (advisory_metadata.economic_status != "ECONOMICALLY_QUALIFIED"
                    and _QUALIFICATION_PROMOTION_RE.search(normalized) is not None):
                raise ValueError("ADVISORY_V2_QUALIFICATION_PROMOTION")
            if (advisory_metadata.risk_profile in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")
                    and _RISK_ESCALATION_RE.search(normalized) is not None):
                raise ValueError("ADVISORY_V2_RISK_PROFILE_ESCALATION")

    advisory = _make_advisory_v2(
        event,
        account,
        tier=tier,
        delivery_label=DELIVERY_LABEL_VERIFIED,
        model_requested=model_requested,
        model_executed=reply.model_executed or UNKNOWN_MODEL,
        now_ms=now_ms,
        grounded_thesis=output["grounded_thesis"],
        contradictory_evidence=output["contradictory_evidence"],
        uncertainty_notes=output["uncertainty_notes"],
        failure_scenarios=output["failure_scenarios"],
        conditional_playbook=output["conditional_playbook"],
        referenced_numbers=refs,
        evidence_refs=evidence_refs,
        verification_status="VERIFIED",
    )
    if len(encode(advisory.to_json_object()).encode("utf-8")) > 3800:
        raise ValueError("ADVISORY_V2_PAYLOAD_TOO_LARGE")
    return advisory
