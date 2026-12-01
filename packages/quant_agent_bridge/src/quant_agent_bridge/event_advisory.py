"""Grounded event advisory contract and a credential-free offline backend."""

from dataclasses import asdict, dataclass, fields
import json
import re
from typing import Literal, Protocol

from quant_core.model import digest, encode
from quant_core.monitoring_contracts import (
    ACCOUNT_STATUSES, MARKET_STATUSES, SHA256_PATTERN, UTC_PATTERN, AccountContextV1, AccountStatus,
    CandidateEventV1, MarketStatus, utc_milliseconds, utc_timestamp,
)
from quant_transport.routes import is_symbol

from .context_reader import parse_strict_json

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


class AdvisoryBackend(Protocol):
    def generate(self, prompt: bytes, *, model_requested: str, max_input_tokens: int,
                 max_output_tokens: int, timeout_ms: int) -> BackendReply:
        """Use the supplied limits for a byte-backed tokenizer and honor the deadline."""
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
