"""Minimal OpportunityAssessmentV1 contract retained for legacy bridge schema imports."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
from typing import Literal

from quant_transport.routes import is_symbol

from .model import digest
from .monitoring_contracts import (
    CODE_PATTERN,
    DECIMAL_PATTERN,
    MARKET_STATUSES,
    SHA256_PATTERN,
    MarketStatus,
    utc_milliseconds,
)

OPPORTUNITY_ASSESSMENT_SCHEMA = "QUANT_OPPORTUNITY_ASSESSMENT_V1"
_SHA = re.compile(SHA256_PATTERN)
_CODE = re.compile(CODE_PATTERN)
_DECIMAL = re.compile(DECIMAL_PATTERN)
_EVIDENCE_REF = re.compile(r"[a-z0-9_]+:[A-Za-z0-9_.:/-]{1,128}")


def _dec(value: Decimal | str | int) -> Decimal:
    if type(value) is bool:
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    if isinstance(value, Decimal):
        number = value
    elif type(value) is int or type(value) is str and _DECIMAL.fullmatch(value) is not None:
        try:
            number = Decimal(value)
        except (ValueError, InvalidOperation) as exc:
            raise ValueError("TRIAGE_DECIMAL_INVALID") from exc
    else:
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    if not number.is_finite():
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    return number


def _assessment_digest(data: dict) -> str:
    return digest({k: v for k, v in data.items() if k != "assessment_id"})


@dataclass(frozen=True, slots=True)
class OpportunityAssessmentV1:
    assessment_id: str
    sample_id: str | None
    symbol: str
    tick_utc: str
    source_card_id: str
    market_status: MarketStatus
    admitted: bool
    admission_reasons: tuple[str, ...]
    soft_score: str | None
    rank: int | None
    rr_net_of_cost: str | None
    evidence_refs: tuple[str, ...]
    schema: Literal["QUANT_OPPORTUNITY_ASSESSMENT_V1"] = OPPORTUNITY_ASSESSMENT_SCHEMA

    def __post_init__(self):
        if self.schema != OPPORTUNITY_ASSESSMENT_SCHEMA:
            raise ValueError("INVALID_ASSESSMENT_SCHEMA")
        if type(self.assessment_id) is not str or _SHA.fullmatch(self.assessment_id) is None:
            raise ValueError("INVALID_ASSESSMENT_ID")
        if self.sample_id is not None and (
            type(self.sample_id) is not str or _SHA.fullmatch(self.sample_id) is None
        ):
            raise ValueError("INVALID_SAMPLE_ID")
        if not is_symbol(self.symbol):
            raise ValueError("INVALID_ASSESSMENT_SYMBOL")
        utc_milliseconds(self.tick_utc)
        if type(self.source_card_id) is not str or _SHA.fullmatch(self.source_card_id) is None:
            raise ValueError("INVALID_SOURCE_CARD_ID")
        if self.market_status not in MARKET_STATUSES:
            raise ValueError("INVALID_MARKET_STATUS")
        if type(self.admitted) is not bool:
            raise ValueError("INVALID_ADMITTED_FLAG")
        if (
            type(self.admission_reasons) is not tuple
            or not self.admission_reasons
            or any(
                type(code) is not str or _CODE.fullmatch(code) is None
                for code in self.admission_reasons
            )
        ):
            raise ValueError("INVALID_ADMISSION_REASONS")
        if (
            type(self.evidence_refs) is not tuple
            or not self.evidence_refs
            or any(
                type(ref) is not str or _EVIDENCE_REF.fullmatch(ref) is None
                for ref in self.evidence_refs
            )
        ):
            raise ValueError("INVALID_EVIDENCE_REFS")
        if self.soft_score is not None:
            _dec(self.soft_score)
        if self.rr_net_of_cost is not None:
            _dec(self.rr_net_of_cost)
        if self.market_status in ("NO_SETUP", "INVALID") and self.admitted:
            raise ValueError("INELIGIBLE_STATUS_ADMITTED")
        if self.admitted:
            if type(self.rank) is not int or self.rank < 1:
                raise ValueError("INVALID_ADMITTED_RANK")
            if self.soft_score is None or self.rr_net_of_cost is None:
                raise ValueError("INVALID_ADMITTED_METRICS")
        elif self.rank is not None:
            raise ValueError("REJECTED_CANDIDATE_RANKED")
        if self.assessment_id != _assessment_digest(self.to_json_object()):
            raise ValueError("ASSESSMENT_DIGEST_MISMATCH")

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["admission_reasons"] = list(self.admission_reasons)
        data["evidence_refs"] = list(self.evidence_refs)
        return data


def validate_opportunity_assessment_v1(value: object) -> OpportunityAssessmentV1:
    expected_keys = {f.name for f in fields(OpportunityAssessmentV1)}
    if type(value) is not dict or value.keys() != expected_keys:
        raise ValueError("INVALID_OPPORTUNITY_ASSESSMENT_FIELDS")
    reasons = value["admission_reasons"]
    refs = value["evidence_refs"]
    if type(reasons) is not list or type(refs) is not list:
        raise ValueError("INVALID_OPPORTUNITY_ASSESSMENT_LISTS")
    return OpportunityAssessmentV1(
        **(
            value
            | {
                "admission_reasons": tuple(reasons),
                "evidence_refs": tuple(refs),
            }
        )
    )
