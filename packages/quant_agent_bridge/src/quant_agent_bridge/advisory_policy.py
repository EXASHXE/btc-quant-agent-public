"""Versioned advisory eligibility and economic qualification card policy.

Uses explicit separate fields `advisory_eligibility`
(`ENGINEERING_QUALIFIED` / `ADVISORY_ELIGIBLE`) and `economic_status`
(`UNVALIDATED` / `FROZEN_CONTROL` / `ECONOMICALLY_QUALIFIED`), avoiding
overlap with API Layer 1/2/3 terminology.

Binds the local Owner grant and catalog qualification to the candidate, its
conditional geometry, and its local risk allocation. Frozen B2 remains
compatible with renderers that do not carry advisory metadata.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, replace
import re
from typing import Literal

from quant_core.monitoring_contracts import (
    CODE_PATTERN,
    MARKET_STATUSES,
    SHA256_PATTERN,
    MarketStatus,
    utc_milliseconds,
)
from quant_core.opportunity_triage import (
    CONFLICT_TAGS,
    HORIZON_LANES,
    OPPOSING_HORIZON_CONFLICT,
    HorizonLane,
)
from quant_core.portfolio_risk import RISK_PROFILES, PositionSizingV1, RiskProfileName
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG
from quant_core.strategy_contracts import (
    GOVERNANCE_CEILINGS, VERSION_RE, StrategyContractError, canonical_sha256,
)

ADVISORY_ELIGIBILITY_POLICY_SCHEMA = "QUANT_ADVISORY_ELIGIBILITY_POLICY_V1"
ADVISORY_ELIGIBILITY_DECISION_SCHEMA = "QUANT_ADVISORY_ELIGIBILITY_DECISION_V1"
ADVISORY_METADATA_SCHEMA = "QUANT_ADVISORY_METADATA_V1"
FROZEN_B2_STRATEGY_ID = "B2_TREND_SETUP_V1"

AdvisoryEligibility = Literal[
    "ENGINEERING_QUALIFIED",
    "ADVISORY_ELIGIBLE",
]
ADVISORY_ELIGIBILITIES: tuple[AdvisoryEligibility, ...] = (
    "ENGINEERING_QUALIFIED",
    "ADVISORY_ELIGIBLE",
)

EconomicStatus = Literal[
    "UNVALIDATED",
    "FROZEN_CONTROL",
    "ECONOMICALLY_QUALIFIED",
]
ECONOMIC_STATUSES: tuple[EconomicStatus, ...] = (
    "UNVALIDATED",
    "FROZEN_CONTROL",
    "ECONOMICALLY_QUALIFIED",
)

ADVISORY_ELIGIBILITY_LABELS: dict[str, str] = {
    "ENGINEERING_QUALIFIED": "工程合格（仅影子观测，禁止个人辅助卡片）",
    "ADVISORY_ELIGIBLE": "个人辅助合格（允许个人辅助卡片，非自动交易）",
}

ECONOMIC_STATUS_BADGE_LABELS: dict[str, str] = {
    "UNVALIDATED": "未完成经济性验证的研究候选（UNVALIDATED）",
    "FROZEN_CONTROL": "冻结对照组 B2（FROZEN_CONTROL）",
    "ECONOMICALLY_QUALIFIED": "已通过经济性验证（ECONOMICALLY_QUALIFIED）",
}

_RISK_PROFILE_RANK: dict[RiskProfileName, int] = {
    "RESEARCH_SHADOW": 0,
    "CONSERVATIVE_PILOT": 1,
    "STANDARD": 2,
    "OWNER_CEILING": 3,
}

_STRATEGY_ID_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9_.:-]{1,63}\Z")
_EPISODE_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
_SHA_RE = re.compile(rf"\A{SHA256_PATTERN}\Z")
_CODE_RE = re.compile(rf"\A{CODE_PATTERN}\Z")
_AUTH_REF_RE = re.compile(r"\A[A-Za-z0-9_.:/@+ -]{4,128}\Z")


def _validate_strategy_id(value: object) -> None:
    if type(value) is not str or _STRATEGY_ID_RE.fullmatch(value) is None:
        raise ValueError("INVALID_STRATEGY_ID")


def _validate_version(value: object, code: str) -> None:
    if type(value) is not str or VERSION_RE.fullmatch(value) is None:
        raise ValueError(code)


def _validate_horizon_lane(value: object) -> None:
    if type(value) is not str or value not in HORIZON_LANES:
        raise ValueError("INVALID_HORIZON_LANE")


def _validate_auth_ref(value: object) -> str:
    if type(value) is not str or not value.strip() or _AUTH_REF_RE.fullmatch(value) is None:
        raise ValueError("INVALID_OWNER_AUTHORIZATION_REF")
    return value


def _validate_qualification_fields(
    advisory_eligibility: object,
    economic_status: object,
    risk_profile: object,
) -> None:
    if type(advisory_eligibility) is not str or advisory_eligibility not in ADVISORY_ELIGIBILITIES:
        raise ValueError("INVALID_ADVISORY_ELIGIBILITY")
    if type(economic_status) is not str or economic_status not in ECONOMIC_STATUSES:
        raise ValueError("INVALID_ECONOMIC_STATUS")
    if type(risk_profile) is not str or risk_profile not in RISK_PROFILES:
        raise ValueError("INVALID_RISK_PROFILE")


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


def is_frozen_b2_strategy(strategy_id: object) -> bool:
    return type(strategy_id) is str and strategy_id == FROZEN_B2_STRATEGY_ID


def is_new_strategy_source(*, card: Mapping | None = None, event: object | None = None) -> bool:
    """Return True iff card/event belongs to a non-B2 / new strategy path."""
    if isinstance(card, Mapping):
        explicit_id = card.get("strategy_id")
        if explicit_id is not None and not is_frozen_b2_strategy(explicit_id):
            return True
        episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
        if card.get("horizon_lane") is not None or episode.get("horizon_lane") is not None:
            if not is_frozen_b2_strategy(explicit_id or card.get("strategy")):
                return True
        legacy_strategy = card.get("strategy")
        if (type(legacy_strategy) is str
                and _STRATEGY_ID_RE.fullmatch(legacy_strategy) is not None
                and not is_frozen_b2_strategy(legacy_strategy)):
            return True
    if event is not None:
        ev_strategy = getattr(event, "strategy", None)
        if type(ev_strategy) is str and not is_frozen_b2_strategy(ev_strategy):
            return True
    return False


@dataclass(frozen=True, slots=True)
class StrategyQualificationRecordV1:
    """Explicit advisory eligibility & economic status record orthogonal to legacy S9 enums."""

    strategy_id: str
    horizon_lane: HorizonLane
    advisory_eligibility: AdvisoryEligibility
    economic_status: EconomicStatus
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"]
    max_risk_profile: RiskProfileName
    strategy_version: str = "1"

    def __post_init__(self):
        _validate_strategy_id(self.strategy_id)
        _validate_version(self.strategy_version, "INVALID_STRATEGY_VERSION")
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_fields(
            self.advisory_eligibility,
            self.economic_status,
            self.max_risk_profile,
        )
        if (type(self.legacy_governance_ceiling) is not str
                or self.legacy_governance_ceiling not in GOVERNANCE_CEILINGS):
            raise ValueError("INVALID_LEGACY_GOVERNANCE_CEILING")
        if self.advisory_eligibility == "ENGINEERING_QUALIFIED" and self.max_risk_profile != "RESEARCH_SHADOW":
            raise ValueError("ENGINEERING_QUALIFIED_MUST_USE_RESEARCH_SHADOW")
        if self.advisory_eligibility == "ENGINEERING_QUALIFIED" and self.economic_status == "ECONOMICALLY_QUALIFIED":
            raise ValueError("ENGINEERING_QUALIFIED_CANNOT_CLAIM_ECONOMICALLY_QUALIFIED")
        if (self.economic_status == "UNVALIDATED"
                and self.max_risk_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")):
            raise ValueError("UNVALIDATED_CANDIDATE_RISK_CAP_EXCEEDED")


@dataclass(frozen=True, slots=True)
class AdvisoryEligibilityDecisionV1:
    """Deterministic eligibility decision that cannot be overridden by any LLM."""

    eligible: bool
    veto_reasons: tuple[str, ...]
    strategy_id: str
    horizon_lane: HorizonLane
    advisory_eligibility: AdvisoryEligibility
    economic_status: EconomicStatus
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"]
    legacy_market_status: MarketStatus
    effective_risk_profile: RiskProfileName
    strategy_version: str = "1"
    policy_version: str = "1"
    owner_authorization_ref: str | None = None
    policy_revoked: bool = False
    policy_valid_from_ms: int | None = None
    policy_valid_until_ms: int | None = None
    candidate_id: str | None = None
    episode_id: str | None = None
    source_publication_sha256: str | None = None
    conflict_tags: tuple[str, ...] = ()
    conflicting_opportunity_ids: tuple[str, ...] = ()
    badge_required: bool = True
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_ADVISORY_ELIGIBILITY_DECISION_V1"] = ADVISORY_ELIGIBILITY_DECISION_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_ELIGIBILITY_DECISION_SCHEMA:
            raise ValueError("INVALID_ELIGIBILITY_DECISION_SCHEMA")
        if (type(self.eligible) is not bool or type(self.badge_required) is not bool
                or type(self.policy_revoked) is not bool):
            raise ValueError("INVALID_ELIGIBILITY_FLAGS")
        if self.trade_execution_enabled is not False:
            raise ValueError("TRADE_EXECUTION_FORBIDDEN")
        _validate_strategy_id(self.strategy_id)
        _validate_version(self.strategy_version, "INVALID_STRATEGY_VERSION")
        _validate_version(self.policy_version, "INVALID_POLICY_VERSION")
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_fields(
            self.advisory_eligibility,
            self.economic_status,
            self.effective_risk_profile,
        )
        if (type(self.legacy_governance_ceiling) is not str
                or self.legacy_governance_ceiling not in GOVERNANCE_CEILINGS):
            raise ValueError("INVALID_LEGACY_GOVERNANCE_CEILING")
        if self.legacy_market_status not in MARKET_STATUSES:
            raise ValueError("INVALID_LEGACY_MARKET_STATUS")
        if self.owner_authorization_ref is not None:
            _validate_auth_ref(self.owner_authorization_ref)
        if self.candidate_id is not None and (
            type(self.candidate_id) is not str or _EPISODE_ID_RE.fullmatch(self.candidate_id) is None
        ):
            raise ValueError("INVALID_CANDIDATE_ID")
        if self.episode_id is not None and (
            type(self.episode_id) is not str or _EPISODE_ID_RE.fullmatch(self.episode_id) is None
        ):
            raise ValueError("INVALID_EPISODE_ID")
        if self.source_publication_sha256 is not None and (
            type(self.source_publication_sha256) is not str
            or _SHA_RE.fullmatch(self.source_publication_sha256) is None
        ):
            raise ValueError("INVALID_SOURCE_PUBLICATION_SHA256")
        if (type(self.veto_reasons) is not tuple
                or any(type(code) is not str or _CODE_RE.fullmatch(code) is None for code in self.veto_reasons)):
            raise ValueError("INVALID_VETO_REASONS")
        if self.eligible and self.veto_reasons:
            raise ValueError("ELIGIBLE_DECISION_CANNOT_HAVE_VETO_REASONS")
        if not self.eligible and not self.veto_reasons:
            raise ValueError("VETOED_DECISION_REQUIRES_REASONS")
        if self.economic_status != "ECONOMICALLY_QUALIFIED" and not self.badge_required:
            raise ValueError("UNVALIDATED_BADGE_REQUIRED")
        _validate_conflicts(self.conflict_tags, self.conflicting_opportunity_ids)

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["veto_reasons"] = list(self.veto_reasons)
        data["conflict_tags"] = list(self.conflict_tags)
        data["conflicting_opportunity_ids"] = list(self.conflicting_opportunity_ids)
        return data


def _conditional_geometry(card: Mapping | None) -> tuple:
    plan = card.get("plan") if isinstance(card, Mapping) else None
    if not isinstance(plan, Mapping):
        return None, (), None, ()
    entry = tuple((key, str(plan[key])) for key in (
        "entry_low", "entry_high", "entry_fill",
    ) if plan.get(key) is not None)
    stop = str(plan["hard_stop"]) if plan.get("hard_stop") is not None else None
    try:
        targets = tuple((str(target["label"]), str(target["price"])) for target in plan.get("targets") or ())
    except (KeyError, TypeError) as exc:
        raise ValueError("INVALID_CONDITIONAL_TARGETS") from exc
    episode = card.get("episode")
    direction = plan.get("direction") or (episode.get("direction") if isinstance(episode, Mapping) else None)
    return direction, entry, stop, targets


@dataclass(frozen=True, slots=True)
class AdvisoryMetadataV1:
    """Candidate-bound deterministic metadata rendered on Card A and optional Card B."""

    strategy_id: str
    horizon_lane: HorizonLane
    advisory_eligibility: AdvisoryEligibility
    economic_status: EconomicStatus
    risk_profile: RiskProfileName
    episode_id: str
    source_publication_sha256: str
    strategy_version: str = "1"
    policy_version: str = "1"
    candidate_id: str | None = None
    owner_authorization_ref: str | None = None
    policy_revoked: bool = False
    policy_valid_from_ms: int | None = None
    policy_valid_until_ms: int | None = None
    conflict_tags: tuple[str, ...] = ()
    conflicting_opportunity_ids: tuple[str, ...] = ()
    legacy_governance_ceiling: Literal["ELIGIBLE_ALLOWED", "SHADOW_ONLY"] | None = None
    market_status: MarketStatus | None = None
    strategy_spec_sha256: str | None = None
    conditional_direction: str | None = None
    conditional_entry: tuple[tuple[str, str], ...] = ()
    conditional_entry_zone: str | None = None
    conditional_stop: str | None = None
    conditional_tp1: str | None = None
    conditional_targets: tuple[tuple[str, str], ...] = ()
    risk_allocation_sha256: str | None = None
    owner_policy_sha256: str | None = None
    binding_sha256: str | None = None
    _authority: AdvisoryEligibilityPolicyV1 | None = field(default=None, repr=False, compare=False)
    sizing_status: Literal["OK", "SIZING_UNAVAILABLE"] | None = None
    sizing_reason_code: str | None = None
    eligibility_vetoed: bool = False
    eligibility_veto_reasons: tuple[str, ...] = ()
    schema: Literal["QUANT_ADVISORY_METADATA_V1"] = ADVISORY_METADATA_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_METADATA_SCHEMA:
            raise ValueError("INVALID_ADVISORY_METADATA_SCHEMA")
        _validate_strategy_id(self.strategy_id)
        _validate_version(self.strategy_version, "INVALID_STRATEGY_VERSION")
        _validate_version(self.policy_version, "INVALID_POLICY_VERSION")
        _validate_horizon_lane(self.horizon_lane)
        _validate_qualification_fields(
            self.advisory_eligibility,
            self.economic_status,
            self.risk_profile,
        )
        if type(self.episode_id) is not str or _EPISODE_ID_RE.fullmatch(self.episode_id) is None:
            raise ValueError("INVALID_EPISODE_ID")
        if (type(self.source_publication_sha256) is not str
                or _SHA_RE.fullmatch(self.source_publication_sha256) is None):
            raise ValueError("INVALID_SOURCE_PUBLICATION_SHA256")
        if self.candidate_id is not None and (
            type(self.candidate_id) is not str or _EPISODE_ID_RE.fullmatch(self.candidate_id) is None
        ):
            raise ValueError("INVALID_CANDIDATE_ID")
        if self.owner_authorization_ref is not None:
            _validate_auth_ref(self.owner_authorization_ref)
        if type(self.policy_revoked) is not bool:
            raise ValueError("INVALID_POLICY_REVOKED_FLAG")
        if self.policy_valid_from_ms is not None and (
            type(self.policy_valid_from_ms) is not int or self.policy_valid_from_ms <= 0
        ):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
        if self.policy_valid_until_ms is not None and (
            type(self.policy_valid_until_ms) is not int or self.policy_valid_until_ms <= 0
        ):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
        if (self.policy_valid_from_ms is not None and self.policy_valid_until_ms is not None
                and self.policy_valid_from_ms >= self.policy_valid_until_ms):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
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
        if not self.eligibility_vetoed and self.economic_status == "UNVALIDATED":
            if self.owner_authorization_ref is None:
                raise ValueError("OWNER_AUTHORIZATION_REF_REQUIRED")
            if self.risk_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT"):
                raise ValueError("UNVALIDATED_CANDIDATE_RISK_PROFILE_FORBIDDEN")

    @property
    def binding_tuple(self) -> tuple[str | None, str, str, str, str, str]:
        return (self.candidate_id, self.episode_id, self.strategy_id, self.strategy_version,
                self.source_publication_sha256, self.policy_version)

    @classmethod
    def from_decision(
        cls,
        decision: AdvisoryEligibilityDecisionV1,
        *,
        authoritative_policy: AdvisoryEligibilityPolicyV1,
        card: Mapping | None = None,
        sizing: PositionSizingV1 | None = None,
        candidate_id: str | None = None,
        episode_id: str | None = None,
        source_publication_sha256: str | None = None,
    ) -> AdvisoryMetadataV1:
        if type(decision) is not AdvisoryEligibilityDecisionV1:
            raise ValueError("ADVISORY_ELIGIBILITY_DECISION_REQUIRED")
        if sizing is not None and type(sizing) is not PositionSizingV1:
            raise ValueError("INVALID_POSITION_SIZING")
        if type(authoritative_policy) is not AdvisoryEligibilityPolicyV1:
            raise ValueError("AUTHORITATIVE_OWNER_ADVISORY_POLICY_REQUIRED")
        authoritative_policy.require_grant_binding(decision)
        direction, entry, stop, targets = _conditional_geometry(card)
        if sizing is not None and (sizing.risk_profile != decision.effective_risk_profile
                                   or (card is not None and sizing.symbol not in (card.get("symbol"), None))):
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        entry_points = dict(entry)
        low, high = entry_points.get("entry_low"), entry_points.get("entry_high")
        entry_zone = f"{low} – {high}" if low is not None and high is not None else entry_points.get("entry_fill")
        card_episode_id = card_pub_sha = card_candidate_id = None
        if isinstance(card, Mapping):
            ep_map = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
            receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
            card_episode_id = card.get("episode_id") or ep_map.get("episode_id")
            card_pub_sha = receipt.get("source_publication_sha256")
            card_candidate_id = card.get("card_id")
        bound_episode_id = episode_id or decision.episode_id or card_episode_id
        bound_pub_sha = source_publication_sha256 or decision.source_publication_sha256 or card_pub_sha
        bound_candidate_id = candidate_id or decision.candidate_id or card_candidate_id
        metadata = cls(
            strategy_id=decision.strategy_id,
            strategy_version=decision.strategy_version,
            horizon_lane=decision.horizon_lane,
            advisory_eligibility=decision.advisory_eligibility,
            economic_status=decision.economic_status,
            risk_profile=decision.effective_risk_profile,
            episode_id=bound_episode_id,
            source_publication_sha256=bound_pub_sha,
            policy_version=decision.policy_version,
            candidate_id=bound_candidate_id,
            owner_authorization_ref=decision.owner_authorization_ref,
            policy_revoked=decision.policy_revoked,
            policy_valid_from_ms=decision.policy_valid_from_ms,
            policy_valid_until_ms=decision.policy_valid_until_ms,
            conflict_tags=decision.conflict_tags,
            conflicting_opportunity_ids=decision.conflicting_opportunity_ids,
            legacy_governance_ceiling=decision.legacy_governance_ceiling,
            market_status=decision.legacy_market_status,
            strategy_spec_sha256=DEFAULT_STRATEGY_CATALOG.get(
                decision.strategy_id, decision.strategy_version,
            ).spec.spec_sha256,
            conditional_direction=direction,
            conditional_entry=entry,
            conditional_entry_zone=entry_zone,
            conditional_stop=stop,
            conditional_tp1=dict(targets).get("TP1"),
            conditional_targets=targets,
            risk_allocation_sha256=canonical_sha256(sizing.to_json_object()) if sizing is not None else None,
            owner_policy_sha256=canonical_sha256(asdict(authoritative_policy)),
            _authority=authoritative_policy,
            sizing_status=sizing.status if sizing is not None else None,
            sizing_reason_code=sizing.reason_code if sizing is not None else None,
            eligibility_vetoed=not decision.eligible,
            eligibility_veto_reasons=decision.veto_reasons,
        )

        return replace(metadata, binding_sha256=metadata.content_sha256())

    def content_sha256(self) -> str:
        return canonical_sha256({
            item.name: getattr(self, item.name) for item in fields(self)
            if item.name not in {"binding_sha256", "_authority"}
        })

    def to_json_object(self) -> dict:
        data = {item.name: getattr(self, item.name) for item in fields(self) if item.name != "_authority"}
        data["conflict_tags"] = list(self.conflict_tags)
        data["conflicting_opportunity_ids"] = list(self.conflicting_opportunity_ids)
        data["eligibility_veto_reasons"] = list(self.eligibility_veto_reasons)
        return data


def require_advisory_metadata_binding(
    advisory_metadata: AdvisoryMetadataV1 | None,
    *,
    card: Mapping | None = None,
    event: object | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
    authoritative_policy: AdvisoryEligibilityPolicyV1 | None = None,
    sizing: PositionSizingV1 | None = None,
) -> None:
    """Fail-closed binding verification for candidate-bound qualification & risk metadata.

    - New-strategy paths MUST supply bound `AdvisoryMetadataV1` (zero metadata-absent fallback).
    - Frozen B2 (`B2_TREND_SETUP_V1`) keeps backward-compatible metadata-optional behavior.
    - Rejects vetoed, revoked, stale/not-yet-active, or mismatched `(candidate_id / episode_id,
      strategy_id, strategy_version, source_publication_sha256, policy_version)` metadata.
    """
    if advisory_metadata is None:
        if is_new_strategy_source(card=card, event=event):
            raise ValueError("ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY")
        return
    if type(advisory_metadata) is not AdvisoryMetadataV1:
        raise ValueError("INVALID_ADVISORY_METADATA")
    if advisory_metadata.eligibility_vetoed:
        raise ValueError("ADVISORY_ELIGIBILITY_VETOED")
    if advisory_metadata.policy_revoked:
        raise ValueError("ADVISORY_METADATA_REVOKED")
    if expected_policy_version is not None and advisory_metadata.policy_version != expected_policy_version:
        raise ValueError("ADVISORY_METADATA_POLICY_VERSION_MISMATCH")

    authority = authoritative_policy if authoritative_policy is not None else advisory_metadata._authority
    if type(authority) is not AdvisoryEligibilityPolicyV1:
        raise ValueError("AUTHORITATIVE_OWNER_ADVISORY_POLICY_REQUIRED")
    if (advisory_metadata.owner_policy_sha256 != canonical_sha256(asdict(authority))
            or advisory_metadata.binding_sha256 != advisory_metadata.content_sha256()):
        raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
    authority.require_grant_binding(advisory_metadata)
    if advisory_metadata.advisory_eligibility != "ADVISORY_ELIGIBLE":
        raise ValueError("ADVISORY_ELIGIBILITY_VETOED")
    if sizing is not None and advisory_metadata.risk_allocation_sha256 != canonical_sha256(sizing.to_json_object()):
        raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")

    check_ms = now_ms
    if check_ms is None and isinstance(card, Mapping) and type(card.get("evaluated_ms")) is int:
        check_ms = card["evaluated_ms"]
    if check_ms is None and event is not None:
        ev_utc = getattr(event, "evaluated_utc", None)
        if type(ev_utc) is str:
            try:
                check_ms = utc_milliseconds(ev_utc)
            except ValueError:
                check_ms = None

    if advisory_metadata.policy_valid_from_ms is not None:
        if type(check_ms) is not int or check_ms < advisory_metadata.policy_valid_from_ms:
            raise ValueError("ADVISORY_METADATA_NOT_YET_ACTIVE")
    if advisory_metadata.policy_valid_until_ms is not None:
        if type(check_ms) is not int or check_ms >= advisory_metadata.policy_valid_until_ms:
            raise ValueError("ADVISORY_METADATA_STALE")

    if isinstance(card, Mapping):
        if card.get("market_status") != advisory_metadata.market_status:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if _conditional_geometry(card) != (
            advisory_metadata.conditional_direction, advisory_metadata.conditional_entry,
            advisory_metadata.conditional_stop,
            advisory_metadata.conditional_targets,
        ):
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        card_strategy = card.get("strategy_id") or card.get("strategy")
        if (type(card_strategy) is str
                and _STRATEGY_ID_RE.fullmatch(card_strategy) is not None
                and card_strategy != advisory_metadata.strategy_id):
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        card_ver = card.get("strategy_version")
        if card_ver is not None and card_ver != advisory_metadata.strategy_version:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
        card_ep = card.get("episode_id") or episode.get("episode_id")
        if card_ep != advisory_metadata.episode_id:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
        card_pub = receipt.get("source_publication_sha256")
        if card_pub != advisory_metadata.source_publication_sha256:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        card_horizon = card.get("horizon_lane") or episode.get("horizon_lane")
        if card_horizon is not None and card_horizon != advisory_metadata.horizon_lane:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if advisory_metadata.candidate_id is not None:
            valid_cids = {cid for cid in (card.get("card_id"), card.get("opportunity_id")) if type(cid) is str}
            if valid_cids and advisory_metadata.candidate_id not in valid_cids:
                raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")

    if event is not None:
        if getattr(event, "market_status", None) != advisory_metadata.market_status:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if getattr(event, "strategy", None) != advisory_metadata.strategy_id:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if getattr(event, "episode_id", None) != advisory_metadata.episode_id:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if getattr(event, "source_publication_sha256", None) != advisory_metadata.source_publication_sha256:
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if advisory_metadata.candidate_id is not None:
            ev_card_id = getattr(event, "source_card_id", None)
            if type(ev_card_id) is str:
                card_opp = card.get("opportunity_id") if isinstance(card, Mapping) else None
                if advisory_metadata.candidate_id not in {ev_card_id, card_opp}:
                    raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")


@dataclass(frozen=True, slots=True)
class AdvisoryEligibilityPolicyV1:
    """Simple local personal advisory policy enforcing owner grant, non-execution & risk caps."""

    allow_unvalidated_personal_advisory: bool = False
    default_risk_profile: RiskProfileName = "CONSERVATIVE_PILOT"
    require_unvalidated_badge: bool = True
    owner_authorization_ref: str | None = None
    policy_version: str = "1"
    revoked: bool = False
    valid_from_ms: int | None = None
    valid_until_ms: int | None = None
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_ADVISORY_ELIGIBILITY_POLICY_V1"] = ADVISORY_ELIGIBILITY_POLICY_SCHEMA

    def __post_init__(self):
        if self.schema != ADVISORY_ELIGIBILITY_POLICY_SCHEMA:
            raise ValueError("INVALID_ADVISORY_POLICY_SCHEMA")
        if (type(self.allow_unvalidated_personal_advisory) is not bool
                or type(self.require_unvalidated_badge) is not bool
                or type(self.revoked) is not bool):
            raise ValueError("INVALID_ADVISORY_POLICY_FLAGS")
        if self.trade_execution_enabled is not False:
            raise ValueError("TRADE_EXECUTION_FORBIDDEN")
        if self.default_risk_profile not in RISK_PROFILES:
            raise ValueError("INVALID_RISK_PROFILE")
        if self.require_unvalidated_badge is not True:
            raise ValueError("UNVALIDATED_BADGE_ENFORCEMENT_MANDATORY")
        _validate_version(self.policy_version, "INVALID_POLICY_VERSION")
        if self.valid_from_ms is not None and (type(self.valid_from_ms) is not int or self.valid_from_ms <= 0):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
        if self.valid_until_ms is not None and (type(self.valid_until_ms) is not int or self.valid_until_ms <= 0):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
        if (self.valid_from_ms is not None and self.valid_until_ms is not None
                and self.valid_from_ms >= self.valid_until_ms):
            raise ValueError("INVALID_POLICY_VALIDITY_WINDOW")
        if self.allow_unvalidated_personal_advisory:
            if self.owner_authorization_ref is None or (
                type(self.owner_authorization_ref) is str and not self.owner_authorization_ref.strip()
            ):
                raise ValueError("OWNER_AUTHORIZATION_REF_REQUIRED")
            _validate_auth_ref(self.owner_authorization_ref)
        elif self.owner_authorization_ref is not None:
            _validate_auth_ref(self.owner_authorization_ref)

    @classmethod
    def owner_personal_advisory_pilot(
        cls,
        *,
        owner_authorization_ref: str,
        default_risk_profile: RiskProfileName = "CONSERVATIVE_PILOT",
        policy_version: str = "1",
        revoked: bool = False,
        valid_from_ms: int | None = None,
        valid_until_ms: int | None = None,
    ) -> AdvisoryEligibilityPolicyV1:
        return cls(
            allow_unvalidated_personal_advisory=True,
            default_risk_profile=default_risk_profile,
            require_unvalidated_badge=True,
            owner_authorization_ref=owner_authorization_ref,
            policy_version=policy_version,
            revoked=revoked,
            valid_from_ms=valid_from_ms,
            valid_until_ms=valid_until_ms,
        )

    @classmethod
    def parse(cls, data: object) -> AdvisoryEligibilityPolicyV1:
        if not isinstance(data, dict) or data.keys() - {item.name for item in fields(cls)}:
            raise ValueError("INVALID_OWNER_ADVISORY_POLICY")
        return cls(**data)

    def qualification_for(self, strategy_id: str, strategy_version: str) -> StrategyQualificationRecordV1:
        try:
            entry = DEFAULT_STRATEGY_CATALOG.get(strategy_id, strategy_version)
        except StrategyContractError as exc:
            raise ValueError("ADVISORY_STRATEGY_NOT_IN_CATALOG") from exc
        if entry.is_synthetic_fixture or entry.retired_replay_only:
            raise ValueError("ADVISORY_STRATEGY_NOT_IN_CATALOG")
        spec = entry.spec
        return StrategyQualificationRecordV1(
            strategy_id=spec.strategy_id,
            strategy_version=spec.version,
            horizon_lane=spec.parameters.get("horizon_lane", "INTRADAY"),
            advisory_eligibility=(
                "ADVISORY_ELIGIBLE" if entry.is_legacy_b2 or self.allow_unvalidated_personal_advisory
                else "ENGINEERING_QUALIFIED"
            ),
            economic_status=entry.economic_status.value,
            legacy_governance_ceiling=spec.governance_ceiling,
            max_risk_profile="STANDARD" if entry.is_legacy_b2 else "CONSERVATIVE_PILOT",
        )

    def require_grant_binding(self, value: AdvisoryEligibilityDecisionV1 | AdvisoryMetadataV1) -> None:
        if (value.owner_authorization_ref, value.policy_version, value.policy_revoked,
                value.policy_valid_from_ms, value.policy_valid_until_ms) != (
            self.owner_authorization_ref, self.policy_version, self.revoked,
            self.valid_from_ms, self.valid_until_ms,
        ):
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        record = self.qualification_for(value.strategy_id, value.strategy_version)
        if isinstance(value, AdvisoryMetadataV1):
            spec = DEFAULT_STRATEGY_CATALOG.get(value.strategy_id, value.strategy_version).spec
            if value.strategy_spec_sha256 != spec.spec_sha256:
                raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")
        if (value.horizon_lane, value.advisory_eligibility, value.economic_status,
                value.legacy_governance_ceiling) != (
            record.horizon_lane, record.advisory_eligibility, record.economic_status,
            record.legacy_governance_ceiling,
        ):
            raise ValueError("ADVISORY_METADATA_BINDING_MISMATCH")

    def evaluate(
        self,
        record: StrategyQualificationRecordV1,
        *,
        legacy_market_status: MarketStatus,
        requested_risk_profile: RiskProfileName | None = None,
        conflict_tags: tuple[str, ...] = (),
        conflicting_opportunity_ids: tuple[str, ...] = (),
        sizing: PositionSizingV1 | None = None,
        now_ms: int | None = None,
        candidate_id: str | None = None,
        episode_id: str | None = None,
        source_publication_sha256: str | None = None,
        card: Mapping | None = None,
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
        if now_ms is not None and (type(now_ms) is not int or now_ms <= 0):
            raise ValueError("INVALID_EVALUATION_CLOCK")

        card_ep = card_pub = card_cid = None
        if isinstance(card, Mapping):
            ep_map = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
            receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
            card_ep = card.get("episode_id") or ep_map.get("episode_id")
            card_pub = receipt.get("source_publication_sha256")
            card_cid = card.get("opportunity_id") or card.get("card_id")

        vetoes: list[str] = []
        if self.revoked:
            vetoes.append("OWNER_AUTHORIZATION_REVOKED")
        if self.valid_from_ms is not None or self.valid_until_ms is not None:
            if now_ms is None:
                vetoes.append("POLICY_EVALUATION_CLOCK_REQUIRED")
            else:
                if self.valid_from_ms is not None and now_ms < self.valid_from_ms:
                    vetoes.append("OWNER_AUTHORIZATION_NOT_YET_ACTIVE")
                if self.valid_until_ms is not None and now_ms >= self.valid_until_ms:
                    vetoes.append("OWNER_AUTHORIZATION_EXPIRED")

        if legacy_market_status not in ("WATCH", "EXECUTABLE"):
            vetoes.append("LEGACY_MARKET_STATUS_INELIGIBLE")
        if record.advisory_eligibility == "ENGINEERING_QUALIFIED":
            vetoes.append("ENGINEERING_ONLY_NOT_ADVISORY_ELIGIBLE")
        elif (record.advisory_eligibility == "ADVISORY_ELIGIBLE"
              and record.economic_status == "UNVALIDATED"
              and not self.allow_unvalidated_personal_advisory):
            vetoes.append("UNVALIDATED_PERSONAL_ADVISORY_DISABLED")

        if _RISK_PROFILE_RANK[effective_profile] > _RISK_PROFILE_RANK[record.max_risk_profile]:
            vetoes.append("RISK_PROFILE_EXCEEDS_QUALIFICATION_CAP")
        if (record.economic_status == "UNVALIDATED"
                and effective_profile not in ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT")):
            vetoes.append("UNVALIDATED_CANDIDATE_RISK_PROFILE_FORBIDDEN")
        if sizing is not None and sizing.risk_profile is not None and sizing.risk_profile != effective_profile:
            vetoes.append("SIZING_RISK_PROFILE_MISMATCH")

        badge_required = (
            self.require_unvalidated_badge
            or record.economic_status != "ECONOMICALLY_QUALIFIED"
        )
        return AdvisoryEligibilityDecisionV1(
            eligible=not vetoes,
            veto_reasons=tuple(dict.fromkeys(vetoes)),
            strategy_id=record.strategy_id,
            strategy_version=record.strategy_version,
            horizon_lane=record.horizon_lane,
            advisory_eligibility=record.advisory_eligibility,
            economic_status=record.economic_status,
            legacy_governance_ceiling=record.legacy_governance_ceiling,
            legacy_market_status=legacy_market_status,
            effective_risk_profile=effective_profile,
            policy_version=self.policy_version,
            owner_authorization_ref=self.owner_authorization_ref,
            policy_revoked=self.revoked,
            policy_valid_from_ms=self.valid_from_ms,
            policy_valid_until_ms=self.valid_until_ms,
            candidate_id=candidate_id or card_cid,
            episode_id=episode_id or card_ep,
            source_publication_sha256=source_publication_sha256 or card_pub,
            conflict_tags=conflict_tags,
            conflicting_opportunity_ids=conflicting_opportunity_ids,
            badge_required=badge_required,
        )


__all__ = [
    "ADVISORY_ELIGIBILITIES",
    "ADVISORY_ELIGIBILITY_DECISION_SCHEMA",
    "ADVISORY_ELIGIBILITY_LABELS",
    "ADVISORY_ELIGIBILITY_POLICY_SCHEMA",
    "ADVISORY_METADATA_SCHEMA",
    "ECONOMIC_STATUSES",
    "ECONOMIC_STATUS_BADGE_LABELS",
    "FROZEN_B2_STRATEGY_ID",
    "OPPOSING_HORIZON_CONFLICT",
    "AdvisoryEligibility",
    "AdvisoryEligibilityDecisionV1",
    "AdvisoryEligibilityPolicyV1",
    "AdvisoryMetadataV1",
    "EconomicStatus",
    "StrategyQualificationRecordV1",
    "is_frozen_b2_strategy",
    "is_new_strategy_source",
    "require_advisory_metadata_binding",
]
