"""Versioned L1/L2/L3 advisory qualification policy and card metadata contract.

Strictly orthogonal to legacy S9 `governance_ceiling` (`ELIGIBLE_ALLOWED` /
`SHADOW_ONLY`) and Core `market_status` (`NO_SETUP` / `WATCH` / `EXECUTABLE` /
`INVALID`) enums: never mutates or silently overloads legacy enums, never
enables Layer 3 trading, and prevents LLM responses from overriding risk or
eligibility vetoes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import re
from typing import Literal

from quant_core.monitoring_contracts import CODE_PATTERN, MARKET_STATUSES, SHA256_PATTERN, MarketStatus
from quant_core.opportunity_triage import (
    CONFLICT_TAGS,
    HORIZON_LANES,
    OPPOSING_HORIZON_CONFLICT,
    HorizonLane,
)
from quant_core.portfolio_risk import RISK_PROFILES, PositionSizingV1, RiskProfileName
from quant_core.strategy_contracts import GOVERNANCE_CEILINGS

ADVISORY_ELIGIBILITY_POLICY_SCHEMA = "QUANT_ADVISORY_ELIGIBILITY_POLICY_V1"
ADVISORY_ELIGIBILITY_DECISION_SCHEMA = "QUANT_ADVISORY_ELIGIBILITY_DECISION_V1"
ADVISORY_METADATA_SCHEMA = "QUANT_ADVISORY_METADATA_V1"

QualificationLevel = Literal[
    "L1_ENGINEERING_QUALIFIED",
    "L2_ADVISORY_ELIGIBLE",
    "L3_ECONOMICALLY_QUALIFIED",
]
QUALIFICATION_LEVELS: tuple[QualificationLevel, ...] = (
    "L1_ENGINEERING_QUALIFIED",
    "L2_ADVISORY_ELIGIBLE",
    "L3_ECONOMICALLY_QUALIFIED",
)

EconomicQualificationStatus = Literal[
    "UNVALIDATED_RESEARCH_CANDIDATE",
    "FROZEN_CONTROL_B2",
    "ECONOMICALLY_QUALIFIED",
]
ECONOMIC_QUALIFICATION_STATUSES: tuple[EconomicQualificationStatus, ...] = (
    "UNVALIDATED_RESEARCH_CANDIDATE",
    "FROZEN_CONTROL_B2",
    "ECONOMICALLY_QUALIFIED",
)

ECONOMIC_QUALIFICATION_BADGE_LABELS: dict[str, str] = {
    "UNVALIDATED_RESEARCH_CANDIDATE": "未完成经济性验证的研究候选（UNVALIDATED_RESEARCH_CANDIDATE）",
    "FROZEN_CONTROL_B2": "冻结对照组 B2（FROZEN_CONTROL_B2）",
    "ECONOMICALLY_QUALIFIED": "已通过经济性验证（ECONOMICALLY_QUALIFIED）",
}

QUALIFICATION_LEVEL_LABELS: dict[str, str] = {
    "L1_ENGINEERING_QUALIFIED": "L1 工程合格（仅影子观测，禁止个人辅助卡片）",
    "L2_ADVISORY_ELIGIBLE": "L2 个人辅助合格（允许辅助卡片，非实盘验证）",
    "L3_ECONOMICALLY_QUALIFIED": "L3 经济性合格（已验证，仍仅限人工复核）",
}

_RISK_PROFILE_RANK: dict[RiskProfileName, int] = {
    "RESEARCH_SHADOW": 0,
    "CONSERVATIVE_PILOT": 1,
    "STANDARD": 2,
    "OWNER_CEILING": 3,
}

_STRATEGY_ID_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9_.:-]{1,63}\Z")
_SHA_RE = re.compile(rf"\A{SHA256_PATTERN}\Z")
_CODE_RE = re.compile(rf"\A{CODE_PATTERN}\Z")
_AUTH_REF_RE = re.compile(r"\A[A-Za-z0-9_.:/@+ -]{4,128}\Z")


def _validate_strategy_id(value: object) -> None:
    if type(value) is not str or _STRATEGY_ID_RE.fullmatch(value) is None:
        raise ValueError("INVALID_STRATEGY_ID")


def _validate_horizon_lane(value: object) -> None:
    if type(value) is not str or value not in HORIZON_LANES:
        raise ValueError("INVALID_HORIZON_LANE")


def _validate_qualification_pair(
    level: object,
    economic_status: object,
    risk_profile: object,
) -> None:
    if type(level) is not str or level not in QUALIFICATION_LEVELS:
        raise ValueError("INVALID_QUALIFICATION_LEVEL")
    if type(economic_status) is not str or economic_status not in ECONOMIC_QUALIFICATION_STATUSES:
        raise ValueError("INVALID_ECONOMIC_QUALIFICATION_STATUS")
    if type(risk_profile) is not str or risk_profile not in RISK_PROFILES:
        raise ValueError("INVALID_RISK_PROFILE")
    if level == "L3_ECONOMICALLY_QUALIFIED" and economic_status != "ECONOMICALLY_QUALIFIED":
        raise ValueError("L3_REQUIRES_ECONOMICALLY_QUALIFIED_STATUS")
    if economic_status == "UNVALIDATED_RESEARCH_CANDIDATE" and level == "L3_ECONOMICALLY_QUALIFIED":
        raise ValueError("UNVALIDATED_CANDIDATE_CANNOT_BE_L3")
    if economic_status == "FROZEN_CONTROL_B2" and level == "L3_ECONOMICALLY_QUALIFIED":
        raise ValueError("FROZEN_CONTROL_CANNOT_CLAIM_L3")


def _validate_conflicts(
    conflict_tags: object,
    conflicting_opportunity_ids: object,
) -> None:
    if (type(conflict_tags) is not tuple
            or any(type(tag) is not str or tag not in CONFLICT_TAGS for tag in conflict_tags)
            or len(set(conflict_tags)) != len(conflict_tags)):
        raise ValueError("INVALID_CONFLICT_TAGS")
    if (type(conflicting_opportunity_ids) is not tuple
            or any(type(cid) is not str or _SHA_RE.fullmatch(cid) is None for cid in conflicting_opportunity_ids)
            or len(set(conflicting_opportunity_ids)) != len(conflicting_opportunity_ids)):
        raise ValueError("INVALID_CONFLICTING_OPPORTUNITY_IDS")
    if conflicting_opportunity_ids and not conflict_tags:
        raise ValueError("CONFLICT_TAG_REQUIRED_FOR_CONFLICT_IDS")


@dataclass(frozen=True, slots=True)
class StrategyQualificationRecordV1:
    """Explicit L1/L2/L3 qualification record orthogonal to legacy S9 enums."""

    strategy_id: str
    horizon_lane: HorizonLane
    qualification_level: QualificationLevel
    economic_qualification_status: EconomicQualificationStatus
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"]
    max_risk_profile: RiskProfileName

    def __post_init__(self):
        _validate_strategy_id(self.strategy_id)
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_pair(
            self.qualification_level,
            self.economic_qualification_status,
            self.max_risk_profile,
        )
        if (type(self.legacy_governance_ceiling) is not str
                or self.legacy_governance_ceiling not in GOVERNANCE_CEILINGS):
            raise ValueError("INVALID_LEGACY_GOVERNANCE_CEILING")
        if self.qualification_level == "L1_ENGINEERING_QUALIFIED" and self.max_risk_profile != "RESEARCH_SHADOW":
            raise ValueError("L1_MUST_USE_RESEARCH_SHADOW_RISK_PROFILE")
        if (self.economic_qualification_status == "UNVALIDATED_RESEARCH_CANDIDATE"
                and self.max_risk_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")):
            raise ValueError("UNVALIDATED_CANDIDATE_RISK_CAP_EXCEEDED")


@dataclass(frozen=True, slots=True)
class AdvisoryEligibilityDecisionV1:
    """Deterministic eligibility decision that cannot be overridden by any LLM."""

    eligible: bool
    veto_reasons: tuple[str, ...]
    strategy_id: str
    horizon_lane: HorizonLane
    qualification_level: QualificationLevel
    economic_qualification_status: EconomicQualificationStatus
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"]
    legacy_market_status: MarketStatus
    effective_risk_profile: RiskProfileName
    conflict_tags: tuple[str, ...] = ()
    conflicting_opportunity_ids: tuple[str, ...] = ()
    badge_required: bool = True
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_ADVISORY_ELIGIBILITY_DECISION_V1"] = ADVISORY_ELIGIBILITY_DECISION_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_ELIGIBILITY_DECISION_SCHEMA:
            raise ValueError("INVALID_ELIGIBILITY_DECISION_SCHEMA")
        if type(self.eligible) is not bool or type(self.badge_required) is not bool:
            raise ValueError("INVALID_ELIGIBILITY_FLAGS")
        if self.trade_execution_enabled is not False:
            raise ValueError("TRADE_EXECUTION_FORBIDDEN")
        _validate_strategy_id(self.strategy_id)
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_pair(
            self.qualification_level,
            self.economic_qualification_status,
            self.effective_risk_profile,
        )
        if (type(self.legacy_governance_ceiling) is not str
                or self.legacy_governance_ceiling not in GOVERNANCE_CEILINGS):
            raise ValueError("INVALID_LEGACY_GOVERNANCE_CEILING")
        if self.legacy_market_status not in MARKET_STATUSES:
            raise ValueError("INVALID_LEGACY_MARKET_STATUS")
        if (type(self.veto_reasons) is not tuple
                or any(type(code) is not str or _CODE_RE.fullmatch(code) is None for code in self.veto_reasons)):
            raise ValueError("INVALID_VETO_REASONS")
        if self.eligible and self.veto_reasons:
            raise ValueError("ELIGIBLE_DECISION_CANNOT_HAVE_VETO_REASONS")
        if not self.eligible and not self.veto_reasons:
            raise ValueError("VETOED_DECISION_REQUIRES_REASONS")
        if self.economic_qualification_status != "ECONOMICALLY_QUALIFIED" and not self.badge_required:
            raise ValueError("UNVALIDATED_BADGE_REQUIRED")
        _validate_conflicts(self.conflict_tags, self.conflicting_opportunity_ids)

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["veto_reasons"] = list(self.veto_reasons)
        data["conflict_tags"] = list(self.conflict_tags)
        data["conflicting_opportunity_ids"] = list(self.conflicting_opportunity_ids)
        return data


@dataclass(frozen=True, slots=True)
class AdvisoryMetadataV1:
    """Verified deterministic metadata rendered on Card A and optional Card B."""

    strategy_id: str
    horizon_lane: HorizonLane
    qualification_level: QualificationLevel
    economic_qualification_status: EconomicQualificationStatus
    risk_profile: RiskProfileName
    conflict_tags: tuple[str, ...] = ()
    conflicting_opportunity_ids: tuple[str, ...] = ()
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"] | None = None
    conditional_entry_zone: str | None = None
    conditional_stop: str | None = None
    conditional_tp1: str | None = None
    sizing_status: Literal["OK", "SIZING_UNAVAILABLE"] | None = None
    sizing_reason_code: str | None = None
    eligibility_vetoed: bool = False
    eligibility_veto_reasons: tuple[str, ...] = ()
    schema: Literal["QUANT_ADVISORY_METADATA_V1"] = ADVISORY_METADATA_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_METADATA_SCHEMA:
            raise ValueError("INVALID_ADVISORY_METADATA_SCHEMA")
        _validate_strategy_id(self.strategy_id)
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_pair(
            self.qualification_level,
            self.economic_qualification_status,
            self.risk_profile,
        )
        _validate_conflicts(self.conflict_tags, self.conflicting_opportunity_ids)
        if self.legacy_governance_ceiling is not None and (
            type(self.legacy_governance_ceiling) is not str
            or self.legacy_governance_ceiling not in GOVERNANCE_CEILINGS
        ):
            raise ValueError("INVALID_LEGACY_GOVERNANCE_CEILING")
        if self.sizing_status is not None and self.sizing_status not in ("OK", "SIZING_UNAVAILABLE"):
            raise ValueError("INVALID_SIZING_STATUS")
        if self.sizing_reason_code is not None and (
            type(self.sizing_reason_code) is not str or _CODE_RE.fullmatch(self.sizing_reason_code) is None
        ):
            raise ValueError("INVALID_SIZING_REASON_CODE")
        if type(self.eligibility_vetoed) is not bool:
            raise ValueError("INVALID_ELIGIBILITY_VETO_FLAG")
        if (type(self.eligibility_veto_reasons) is not tuple
                or any(type(code) is not str or _CODE_RE.fullmatch(code) is None
                       for code in self.eligibility_veto_reasons)):
            raise ValueError("INVALID_ELIGIBILITY_VETO_REASONS")
        if self.eligibility_vetoed and not self.eligibility_veto_reasons:
            raise ValueError("ELIGIBILITY_VETO_REASONS_REQUIRED")
        if not self.eligibility_vetoed and self.eligibility_veto_reasons:
            raise ValueError("UNVETOED_METADATA_CANNOT_HAVE_VETO_REASONS")
        if (not self.eligibility_vetoed
                and self.economic_qualification_status == "UNVALIDATED_RESEARCH_CANDIDATE"
                and self.risk_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")):
            raise ValueError("UNVALIDATED_CANDIDATE_RISK_PROFILE_FORBIDDEN")

    @classmethod
    def from_decision(
        cls,
        decision: AdvisoryEligibilityDecisionV1,
        *,
        card: Mapping | None = None,
        sizing: PositionSizingV1 | None = None,
    ) -> AdvisoryMetadataV1:
        if type(decision) is not AdvisoryEligibilityDecisionV1:
            raise ValueError("ADVISORY_ELIGIBILITY_DECISION_REQUIRED")
        if sizing is not None and type(sizing) is not PositionSizingV1:
            raise ValueError("INVALID_POSITION_SIZING")
        entry_zone = stop_text = tp1_text = None
        if isinstance(card, Mapping) and isinstance(card.get("plan"), Mapping):
            plan = card["plan"]
            low, high = plan.get("entry_low"), plan.get("entry_high")
            if low is not None and high is not None:
                entry_zone = f"{low} – {high}"
            elif plan.get("entry_fill") is not None:
                entry_zone = str(plan["entry_fill"])
            if plan.get("hard_stop") is not None:
                stop_text = str(plan["hard_stop"])
            for target in plan.get("targets") or ():
                if isinstance(target, Mapping) and target.get("label") == "TP1" and target.get("price") is not None:
                    tp1_text = str(target["price"])
                    break
        return cls(
            strategy_id=decision.strategy_id,
            horizon_lane=decision.horizon_lane,
            qualification_level=decision.qualification_level,
            economic_qualification_status=decision.economic_qualification_status,
            risk_profile=decision.effective_risk_profile,
            conflict_tags=decision.conflict_tags,
            conflicting_opportunity_ids=decision.conflicting_opportunity_ids,
            legacy_governance_ceiling=decision.legacy_governance_ceiling,
            conditional_entry_zone=entry_zone,
            conditional_stop=stop_text,
            conditional_tp1=tp1_text,
            sizing_status=sizing.status if sizing is not None else None,
            sizing_reason_code=sizing.reason_code if sizing is not None else None,
            eligibility_vetoed=not decision.eligible,
            eligibility_veto_reasons=decision.veto_reasons,
        )

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["conflict_tags"] = list(self.conflict_tags)
        data["conflicting_opportunity_ids"] = list(self.conflicting_opportunity_ids)
        data["eligibility_veto_reasons"] = list(self.eligibility_veto_reasons)
        return data


@dataclass(frozen=True, slots=True)
class AdvisoryEligibilityPolicyV1:
    """Explicit L1/L2/L3 personal advisory policy enforcing non-execution and risk caps."""

    allow_l2_personal_advisory: bool = False
    default_risk_profile: RiskProfileName = "CONSERVATIVE_PILOT"
    require_unvalidated_badge: bool = True
    owner_authorization_ref: str | None = None
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_ADVISORY_ELIGIBILITY_POLICY_V1"] = ADVISORY_ELIGIBILITY_POLICY_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_ELIGIBILITY_POLICY_SCHEMA:
            raise ValueError("INVALID_ADVISORY_POLICY_SCHEMA")
        if type(self.allow_l2_personal_advisory) is not bool or type(self.require_unvalidated_badge) is not bool:
            raise ValueError("INVALID_ADVISORY_POLICY_FLAGS")
        if self.trade_execution_enabled is not False:
            raise ValueError("TRADE_EXECUTION_FORBIDDEN")
        if self.default_risk_profile not in RISK_PROFILES:
            raise ValueError("INVALID_RISK_PROFILE")
        if self.require_unvalidated_badge is not True:
            raise ValueError("UNVALIDATED_BADGE_ENFORCEMENT_MANDATORY")
        if self.owner_authorization_ref is not None and (
            type(self.owner_authorization_ref) is not str
            or _AUTH_REF_RE.fullmatch(self.owner_authorization_ref) is None
        ):
            raise ValueError("INVALID_OWNER_AUTHORIZATION_REF")

    @classmethod
    def owner_l2_pilot(
        cls,
        *,
        owner_authorization_ref: str,
        default_risk_profile: RiskProfileName = "CONSERVATIVE_PILOT",
    ) -> AdvisoryEligibilityPolicyV1:
        return cls(
            allow_l2_personal_advisory=True,
            default_risk_profile=default_risk_profile,
            require_unvalidated_badge=True,
            owner_authorization_ref=owner_authorization_ref,
        )

    def evaluate(
        self,
        record: StrategyQualificationRecordV1,
        *,
        legacy_market_status: MarketStatus,
        requested_risk_profile: RiskProfileName | None = None,
        conflict_tags: tuple[str, ...] = (),
        conflicting_opportunity_ids: tuple[str, ...] = (),
        sizing: PositionSizingV1 | None = None,
    ) -> AdvisoryEligibilityDecisionV1:
        """Evaluate advisory eligibility without mutating legacy Core or S9 enums."""
        if type(record) is not StrategyQualificationRecordV1:
            raise ValueError("STRATEGY_QUALIFICATION_RECORD_REQUIRED")
        if legacy_market_status not in MARKET_STATUSES:
            raise ValueError("INVALID_LEGACY_MARKET_STATUS")
        effective_profile = self.default_risk_profile if requested_risk_profile is None else requested_risk_profile
        if effective_profile not in RISK_PROFILES:
            raise ValueError("INVALID_RISK_PROFILE")
        _validate_conflicts(conflict_tags, conflicting_opportunity_ids)
        if sizing is not None and type(sizing) is not PositionSizingV1:
            raise ValueError("INVALID_POSITION_SIZING")

        vetoes: list[str] = []
        if legacy_market_status not in ("WATCH", "EXECUTABLE"):
            vetoes.append("LEGACY_MARKET_STATUS_INELIGIBLE")
        if record.qualification_level == "L1_ENGINEERING_QUALIFIED":
            vetoes.append("L1_ONLY_NOT_ADVISORY_ELIGIBLE")
        elif record.qualification_level == "L2_ADVISORY_ELIGIBLE" and not self.allow_l2_personal_advisory:
            vetoes.append("L2_ADVISORY_POLICY_DISABLED")

        if _RISK_PROFILE_RANK[effective_profile] > _RISK_PROFILE_RANK[record.max_risk_profile]:
            vetoes.append("RISK_PROFILE_EXCEEDS_QUALIFICATION_CAP")
        if (record.economic_qualification_status == "UNVALIDATED_RESEARCH_CANDIDATE"
                and effective_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")):
            vetoes.append("UNVALIDATED_CANDIDATE_RISK_PROFILE_FORBIDDEN")
        if sizing is not None and sizing.risk_profile is not None and sizing.risk_profile != effective_profile:
            vetoes.append("SIZING_RISK_PROFILE_MISMATCH")

        badge_required = (
            self.require_unvalidated_badge
            or record.economic_qualification_status != "ECONOMICALLY_QUALIFIED"
        )
        return AdvisoryEligibilityDecisionV1(
            eligible=not vetoes,
            veto_reasons=tuple(dict.fromkeys(vetoes)),
            strategy_id=record.strategy_id,
            horizon_lane=record.horizon_lane,
            qualification_level=record.qualification_level,
            economic_qualification_status=record.economic_qualification_status,
            legacy_governance_ceiling=record.legacy_governance_ceiling,
            legacy_market_status=legacy_market_status,
            effective_risk_profile=effective_profile,
            conflict_tags=conflict_tags,
            conflicting_opportunity_ids=conflicting_opportunity_ids,
            badge_required=badge_required,
        )


__all__ = [
    "ADVISORY_ELIGIBILITY_DECISION_SCHEMA",
    "ADVISORY_ELIGIBILITY_POLICY_SCHEMA",
    "ADVISORY_METADATA_SCHEMA",
    "ECONOMIC_QUALIFICATION_BADGE_LABELS",
    "ECONOMIC_QUALIFICATION_STATUSES",
    "OPPOSING_HORIZON_CONFLICT",
    "QUALIFICATION_LEVELS",
    "QUALIFICATION_LEVEL_LABELS",
    "AdvisoryEligibilityDecisionV1",
    "AdvisoryEligibilityPolicyV1",
    "AdvisoryMetadataV1",
    "EconomicQualificationStatus",
    "QualificationLevel",
    "StrategyQualificationRecordV1",
]
