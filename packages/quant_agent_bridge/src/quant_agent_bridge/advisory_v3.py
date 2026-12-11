"""Public-only, publication-bound advisory contract. No decision or transport authority."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.resources import as_file, files
from pathlib import Path
from typing import Literal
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

from ._primitives import card_evidence
from .advisory_types import (
    _BUSINESS_DECIMAL,
    _COMMAND_RE,
    _FABRICATED_PROB_RE,
    _ORDER_REFERENCE_ID,
    _OVERRIDE_VETO_RE,
    _PROMOTION_RE,
    _QUALIFICATION_PROMOTION_RE,
    _SECRET_MARKER,
    DELIVERY_LABEL_CRITICAL_BYPASS,
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    DELIVERY_LABELS,
    ROUTING_TIERS,
    UNKNOWN_MODEL,
    BackendReply,
    RoutingTier,
    estimate_tokens,
    valid_model,
    valid_provider_usage,
)
from .context_reader import extract_verified_atr, parse_strict_json
from .review_privacy import redact_untrusted_text

ADVISORY_V2_SCHEMA = "QUANT_EVENT_ADVISORY_V2"
VERIFICATION_STATUSES_V2 = ("VERIFIED", "REJECTED_FALLBACK", "BYPASSED_CRITICAL")


def _safe_order_reference(value: str) -> bool:
    return (
        _ORDER_REFERENCE_ID.fullmatch(value) is not None
        and (value.isdecimal() or (redact_untrusted_text(value) == value and _SECRET_MARKER.search(value) is None))
    )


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


def _advisory_id(data: dict) -> str:
    return digest({key: value for key, value in data.items() if key != "advisory_id"})


@dataclass(frozen=True, slots=True)
class NumericReferenceV2:
    field: str
    value: str

    def __post_init__(self):
        if (
            type(self.field) is not str
            or not 1 <= len(self.field) <= 96
            or re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", self.field) is None
        ):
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
        if (
            self.kind not in ("CANDIDATE_EVENT", "CORE_CARD", "SOURCE_PUBLICATION")
            or type(self.source_id) is not str
            or re.fullmatch(SHA256_PATTERN, self.source_id) is None
        ):
            raise ValueError("INVALID_ADVISORY_V2_EVIDENCE_REF")


def _source_references(source) -> tuple[EvidenceReferenceV2, ...]:
    return (
        EvidenceReferenceV2("CANDIDATE_EVENT", source.event_id),
        EvidenceReferenceV2("CORE_CARD", source.source_card_id),
        EvidenceReferenceV2("SOURCE_PUBLICATION", source.source_publication_sha256),
    )


def _parse_evidence_refs(value: object) -> tuple[EvidenceReferenceV2, ...]:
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
        if (
            self.schema != ADVISORY_V2_SCHEMA
            or not is_symbol(self.symbol)
            or self.core_market_status not in MARKET_STATUSES
            or self.account_context_status not in ACCOUNT_STATUSES
            or self.routing_tier not in ROUTING_TIERS
            or self.delivery_label not in DELIVERY_LABELS
            or self.verification_status not in VERIFICATION_STATUSES_V2
            or not valid_model(self.model_requested)
            or self.model_executed not in (self.model_requested, UNKNOWN_MODEL)
            or utc_milliseconds(self.generated_utc) < utc_milliseconds(self.tick_utc)
        ):
            raise ValueError("INVALID_ADVISORY_V2_FIELDS")
        if (
            type(self.grounded_thesis) is not str
            or not 1 <= len(self.grounded_thesis) <= 800
            or type(self.conditional_playbook) is not str
            or not 1 <= len(self.conditional_playbook) <= 600
        ):
            raise ValueError("INVALID_ADVISORY_V2_TEXT")
        for seq_name in ("contradictory_evidence", "uncertainty_notes", "failure_scenarios"):
            seq = getattr(self, seq_name)
            if (
                type(seq) is not tuple
                or len(seq) > 8
                or any(type(item) is not str or not 1 <= len(item) <= 300 for item in seq)
            ):
                raise ValueError("INVALID_ADVISORY_V2_LISTS")
        if (
            type(self.referenced_numbers) is not tuple
            or len(self.referenced_numbers) > 32
            or any(type(ref) is not NumericReferenceV2 for ref in self.referenced_numbers)
        ):
            raise ValueError("INVALID_ADVISORY_V2_NUMBERS")
        if (
            type(self.evidence_refs) is not tuple
            or any(
                type(ref) is not EvidenceReferenceV2 or ref not in _source_references(self)
                for ref in self.evidence_refs
            )
            or len(set(self.evidence_refs)) != len(self.evidence_refs)
        ):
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
            self.grounded_thesis,
            self.conditional_playbook,
            *self.contradictory_evidence,
            *self.uncertainty_notes,
            *self.failure_scenarios,
        )
        for text in all_texts:
            text = normalize("NFKC", text)
            if (
                redact_untrusted_text(text) != text
                or _SECRET_MARKER.search(re.sub(r"\bliquidity\b", "", text, flags=re.IGNORECASE))
            ):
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


def validate_advisory_result(value: object) -> EventAdvisoryV2:
    """Validate a persisted or rendered candidate advisory payload."""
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
    return EventAdvisoryV2(
        **(
            value
            | {
                "contradictory_evidence": tuple(value["contradictory_evidence"]),
                "uncertainty_notes": tuple(value["uncertainty_notes"]),
                "failure_scenarios": tuple(value["failure_scenarios"]),
                "referenced_numbers": tuple(refs),
                "evidence_refs": _parse_evidence_refs(value["evidence_refs"]) if "evidence_refs" in value else (),
            }
        )
    )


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
    return validate_advisory_result(data | {"advisory_id": _advisory_id(data)})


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
        for key in (
            "entry_low",
            "entry_high",
            "entry_fill",
            "hard_stop",
            "invalidation_price",
            "unit_stop_loss_usdt",
            "first_obstacle_after_cost_r",
        ):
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
        for key in (
            "total_equity_usdt",
            "available_margin_usdt",
            "initial_margin_usdt",
            "gross_exposure_usdt",
            "net_exposure_usdt",
            "effective_leverage",
            "open_position_count",
        ):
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
        for key in (
            "quantity",
            "notional_usdt",
            "actual_risk_usdt",
            "effective_risk_budget_usdt",
            "per_trade_budget_usdt",
            "existing_portfolio_risk_usdt",
            "remaining_portfolio_risk_budget_usdt",
            "correlated_cluster_budget_usdt",
            "estimated_margin_usdt",
            "post_trade_leverage",
        ):
            put(f"sizing.{key}", getattr(sizing, key))

    return registry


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
    """Build allowlisted causal context (ATR, trigger geometry, fees/funding/quote provenance)."""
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
            if type((funding_blk.get("values") or {}).get("age_ms")) is int
            else None,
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

    quote_obs = card_ctx.get("quote") if isinstance(card_ctx.get("quote"), Mapping) else {}
    depth_obs = card_ctx.get("depth") if isinstance(card_ctx.get("depth"), Mapping) else {}
    origin = (
        receipt.get("source_origin")
        if receipt.get("source_origin") in ("PERSONAL_TRANSPORT_V3", "FIXTURE", "LOOPBACK")
        else None
    )
    quote_provenance = {
        "source_origin": origin,
        "source_lane": event.source_lane,
        "source_publication_sha256": event.source_publication_sha256,
        "bar_cutoff_utc": event.market.bar_cutoff_utc,
        "source_published_utc": event.market.source_published_utc,
        "quote_age_ms": _safe_age_ms(quote_obs),
        "mark_age_ms": _safe_age_ms(mark_obs),
        "depth_age_ms": _safe_age_ms(depth_obs),
        "radar_context_status": (
            ctx.get("context_status")
            if isinstance(ctx, Mapping) and ctx.get("context_status") in ("OK", "PARTIAL", "UNAVAILABLE")
            else None
        ),
        "radar_basis": (
            ctx.get("basis")
            if isinstance(ctx, Mapping) and ctx.get("basis") in ("DURABLE_PUBLICATION", "SYNTHETIC")
            else None
        ),
    }

    return {
        "trigger_geometry": trigger_geometry,
        "atr": atr_context,
        "fees_and_costs": fees_context,
        "funding_provenance": funding_context,
        "quote_provenance": quote_provenance,
    }

REQUEST = "QUANT_AI_ADVISORY_V3_REQUEST"
RESPONSE = "QUANT_AI_ADVISORY_V3"
SKILL_VERSION = "3.0.1"
KNOWLEDGE_VERSION = "2026-12-09.1"
POLICY_VERSION = "3.0.1"
STATES = {"NO_SETUP", "WATCH", "EXECUTABLE", "INVALID", "SOURCE_BLOCKED"}
SCOPES = {"MARKET", "INSPECTION", "CANDIDATE"}
CLASSES = {"DIRECT", "CERTIFIED_DERIVED", "PROXY", "KNOWLEDGE", "UNAVAILABLE"}
LIMITS = {"MARKET": (100, 240), "INSPECTION": (90, 240), "NO_SETUP": (60, 120),
          "WATCH": (80, 180), "EXECUTABLE": (100, 240), "STRONG": (100, 500),
          "INVALID": (50, 80), "SOURCE_BLOCKED": (40, 60)}
TIER_LIMITS = {"FAST": (4096, 512, 45000), "STRONG": (8192, 1024, 60000)}
# Historical completed payloads measured up to 542 envelope tokens; visible-copy
# budgets remain unchanged and are enforced independently below.
JSON_ENVELOPE_LIMITS = {"FAST": 640, "STRONG": 768}
CLAIMS = ("thesis", "supporting_evidence", "contradictory_evidence",
          "conditional_scenarios", "watch_conditions", "limitations")
BINDINGS = ("request_id", "snapshot_id", "scope", "core_status", "tier",
            "skill_version", "skill_sha256", "publication_generation",
            "knowledge_version", "policy_version", "evidence_digest")
KNOWLEDGE = (
    ("B2", ("Frozen B2 trend pullback / early continuation; engineering baseline only. "
            "Daily background and four-hour regime constrain hourly setup; closed trigger and current quote determine actionability.")),
    ("RISK", ("WATCH is pre-execution analysis; no execution without Core confirmation. "
              "Adverse structure, chasing, costs and stale evidence can invalidate geometry. No shadow strategy promotion.")),
    ("RESEARCH", ("CROWDING_EXHAUSTION_SWING_REV_V1 prospective shadow only; "
                  "L2 comparison was against price-only control, not Frozen B2. FLOW_VOL_TREND_V1 and ATR-floor trial failed; no strategy change.")),
)
_SHA = re.compile(r"[a-f0-9]{64}")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:/ -]{1,120}")
_CN_NUM = "零〇一二两三四五六七八九十百千万亿"
_CN_NUM_EXPR = rf"(?:[{_CN_NUM}]+(?:[到至][{_CN_NUM}]+)?(?:几|多)?|半)"
_NUMERIC_FACT_RE = re.compile(
    rf"(?<!第)(?:百分之[{_CN_NUM}]+|[{_CN_NUM}]+分之[{_CN_NUM}]+|"
    rf"{_CN_NUM_EXPR}(?:点[{_CN_NUM}]+)?(?:半|[%％]|倍|次|个|根|枚|张|位|档|笔|单|"
    rf"美元|美金|USDT|BTC|ETH|SOL|小时|分钟|天|周|日|月|年|基点|bps?|元|块|成))",
    re.IGNORECASE,
)

_NEGATED_PROMOTION_PREFIX_RE = re.compile(
    r"(?:暂无|尚无|没有|并无|未出现|未形成|尚未形成|尚未达到|未达到|未满足|不满足|"
    r"不具备|不具|不能|不可|不宜|不建议|禁止|拒绝|不|无|not(?:\s+yet)?|never|non[- ]?)\s*$",
    re.IGNORECASE,
)


def _positive_status_promotion(text: str) -> bool:
    """Ignore explicit denials while still rejecting affirmative status promotion."""
    for match in _PROMOTION_RE.finditer(text):
        prefix = text[max(0, match.start() - 24):match.start()]
        if _NEGATED_PROMOTION_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def _strip_cited_evidence_codes(text: str, refs, evidence: dict) -> str:
    """Exclude only exact alphanumeric project codes that this claim explicitly cites."""
    if type(refs) is not list or type(evidence) is not dict:
        return text
    evidence_codes = {
        key.rsplit(".", 1)[-1]
        for key in evidence
        if type(key) is str
        and re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}", key.rsplit(".", 1)[-1], re.IGNORECASE)
        and re.search(r"[0-9]", key.rsplit(".", 1)[-1])
    }
    cited_codes = {
        ref.rsplit(".", 1)[-1]
        for ref in refs if type(ref) is str and "." in ref
    }
    for code in sorted(evidence_codes & cited_codes, key=len, reverse=True):
        token = re.compile(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", re.IGNORECASE)
        text = token.sub("", text)
    return text


def _require(condition, code):
    if not condition:
        raise ValueError("ADVISORY_V3_" + code)

def _number(raw):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
        return format(val, "f") if val.is_finite() and abs(val.adjusted()) <= 30 else None
    except (InvalidOperation, ValueError):
        return None

def _code(raw):
    return raw if isinstance(raw, str) and _SAFE_CODE.fullmatch(raw) else None

def route(*, scope, status, explicit=False, deep=False, material=False, periodic=False, conflict=False):
    """Pure routing; callers must establish freshness, provider configuration and durable budget."""
    _require(scope in SCOPES and status in STATES, "ROUTE_INPUT")
    if status in {"INVALID", "SOURCE_BLOCKED"}:
        return "ZERO"
    if scope == "MARKET":
        if not (explicit or periodic or material):
            return "ZERO"
    elif not (explicit or material):
        return "ZERO"
    if explicit and deep or conflict and (explicit or material or periodic):
        return "STRONG"
    return "FAST"

def deterministic_reason(status):
    return {"INVALID": "当前机会已失效，以核心失效条件为准。",
            "SOURCE_BLOCKED": "数据源不可用，暂无可靠研判依据。",
            "NO_SETUP": "核心未识别有效设置，等待结构变化。",
            "WATCH": "观察阶段，尚未满足核心执行条件。",
            "EXECUTABLE": "核心条件已满足，仍以有效期和风险事实为准。"}[status]

@dataclass(frozen=True)
class EvidenceBundle:
    payload: bytes

    @property
    def body(self):
        return parse_strict_json(self.payload)

    @property
    def prompt(self):
        return self.payload

class _Builder:
    def __init__(self):
        self.evidence, self.numbers = {}, {}

    def add(self, ref, kind, value):
        _require(ref not in self.evidence and kind in CLASSES, "DUPLICATE_EVIDENCE")
        self.evidence[ref] = [kind if value is not None else "UNAVAILABLE", value]

    def num(self, ref, kind, value):
        exact = _number(value)
        self.add(ref, kind, exact)
        if exact is not None:
            self.numbers[ref] = exact

def closed_bar_behavior(bars, history):
    """Classify last finalized 4H volume against prior five contiguous bars; not order flow."""
    if history is None or len(history.points) < 6:
        return None
    try:
        by_end = {b.end_ms: b for b in bars}
        points = history.points[-6:]
        selected = [by_end[t] for t, _ in points]
        if any(Decimal(str(b.close)) != close for b, (_, close) in zip(selected, points)):
            return None
        volumes = [Decimal(str(b.volume)) for b in selected]
        if any(not v.is_finite() or v < 0 for v in volumes):
            return None
        baseline = sum(volumes[:-1]) / 5
        if baseline <= 0:
            return None
        last = selected[-1]
        price = "UP" if last.close > last.open else "DOWN" if last.close < last.open else "FLAT"
        activity = "ELEVATED" if volumes[-1] > baseline * Decimal("1.5") else (
            "LOW" if volumes[-1] < baseline * Decimal("0.67") else "NORMAL")
        return (history.cutoff_ms, history.published_ms, price + "_" + activity)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None


def _status(row):
    return row.disposition if row.disposition in STATES else "SOURCE_BLOCKED"

def build_bundle(captured, *, scope, snapshot_id, tier, symbol=None, event=None, card=None, context=None,
                 skill_sha256=None):
    """Only allowlisted, prevalidated public projections; no account or journal payload."""
    view = captured.view
    _require(scope in SCOPES and tier in {"ZERO", *TIER_LIMITS}, "SCOPE")
    _require(isinstance(snapshot_id, str) and _SHA.fullmatch(snapshot_id), "SNAPSHOT")
    _require(view.evidence_lane == "GENUINE" and isinstance(view.source_publication_sha256, str)
             and _SHA.fullmatch(view.source_publication_sha256) and type(view.as_of_ms) is int, "PUBLICATION")
    manifest = getattr(captured, "publication_manifest", None)
    expected_symbols = manifest.get("expected_symbols") if type(manifest) is dict else None
    completed_symbols = manifest.get("completed_symbols") if type(manifest) is dict else None
    generation = manifest.get("generation_id") if type(manifest) is dict else None
    _require(type(manifest) is dict and manifest.get("status") == "READY"
             and type(expected_symbols) is list and expected_symbols == completed_symbols
             and set(expected_symbols) == {row.symbol for row in view.rows}
             and all(row.valid_fact for row in view.rows)
             and manifest.get("card_ids") == {row.symbol: row.card_id for row in view.rows}
             and type(generation) is str and _SHA.fullmatch(generation)
             and type(manifest.get("bar_cutoff_venue_ms")) is int
             and manifest.get("source_publication_sha256") == view.source_publication_sha256
             and manifest.get("source_scan_id") == view.source_scan_id
             and manifest.get("source_published_venue_ms") == view.as_of_ms, "PUBLICATION_INCOMPLETE")
    if skill_sha256 is None:
        skill_sha256 = _load_default_skill_sha256()
    _require(type(skill_sha256) is str and _SHA.fullmatch(skill_sha256), "SKILL_SHA256")
    rows = list(view.rows) if scope == "MARKET" else [r for r in view.rows if r.symbol == symbol]
    _require(bool(rows) and (scope == "MARKET" or len(rows) == 1), "SYMBOL")
    if scope == "MARKET":
        # Aggregate state is a deterministic summary, not a new Core candidate.
        states = {_status(r) for r in rows if r.valid_fact}
        status = next((s for s in ("EXECUTABLE", "WATCH", "NO_SETUP", "INVALID") if s in states), "SOURCE_BLOCKED")
    else:
        status = _status(rows[0])
        _require(snapshot_id == rows[0].card_id, "CARD_BINDING")
    b = _Builder()
    for row in rows:
        p = row.symbol + "."
        c = captured.cards.get(row.symbol)
        if row.valid_fact:
            _require(c is not None and c["card_id"] == row.card_id and card_evidence(c) == "GENUINE", "CARD")
            receipt = c.get("evaluation_receipt") or {}
            _require((receipt.get("source_publication_sha256"), receipt.get("source_scan_id"),
                      receipt.get("bar_cutoff_venue_ms"), receipt.get("source_published_venue_ms")) ==
                     (view.source_publication_sha256, view.source_scan_id,
                      manifest["bar_cutoff_venue_ms"], view.as_of_ms), "MIXED_PUBLICATION")
        b.add(p+"state", "CERTIFIED_DERIVED", _status(row))
        if not row.valid_fact:
            b.add(p+"coverage", "UNAVAILABLE", None)
            continue
        b.add(p+"structure", "CERTIFIED_DERIVED", _code(row.structure_bucket))
        b.add(p+"daily_tone", "CERTIFIED_DERIVED", _code(row.daily_tone))
        b.add(p+"reason", "CERTIFIED_DERIVED", _code(row.dominant_blocker))
        b.add(p+"direction", "CERTIFIED_DERIVED", _code(row.direction))
        for key, kind, raw in (
            ("price", "DIRECT", row.latest_price),
            ("change_4h_pct", "CERTIFIED_DERIVED", row.change_4h_pct),
            ("funding", "DIRECT", row.funding_rate),
            ("oi", "DIRECT", row.oi_base),
            ("oi_delta", "CERTIFIED_DERIVED", row.oi_delta_base),
            ("atr_4h", "CERTIFIED_DERIVED", row.atr_4h),
            ("atr_1h", "CERTIFIED_DERIVED", row.atr_1h),
            ("spread", "PROXY", row.spread_usdt),
        ):
            b.num(p+key, kind, raw)
        b.add(p+"funding_source", "DIRECT", _code(row.funding_provenance))
        b.add(p+"oi_source", "DIRECT", _code(row.oi_provenance))
        b.add(p+"liquidity_source", "PROXY", _code(row.liquidity_source))
        if scope != "MARKET":
            from .mtf_regime_view import build_mtf_regime_view

            mtf = build_mtf_regime_view(c, market_context=captured.contexts.get(row.symbol), now_ms=view.as_of_ms)
            b.add(p+"alignment", "CERTIFIED_DERIVED", mtf.alignment_state)
            for layer in mtf.layers:
                b.add(p+"mtf."+layer.frame, "CERTIFIED_DERIVED",
                      [layer.bar_state, layer.direction, layer.freshness, layer.background_bias]
                      if layer.bar_state not in {"UNAVAILABLE", "UNKNOWN", "STALE"} else None)
        # Close-only bounded projection: no raw time series or private data.
        hist = captured.history_by_symbol.get(row.symbol)
        if hist and hist.published_ms == view.as_of_ms and hist.cutoff_ms == receipt.get("bar_cutoff_venue_ms"):
            points = hist.points
            if len(points) >= 3:
                last = points[-1][1]
                b.add(p+"recent_close_path", "PROXY",
                      "UP" if last > points[-2][1] > points[-3][1] else
                      "DOWN" if last < points[-2][1] < points[-3][1] else "MIXED")
        if p+"recent_close_path" not in b.evidence:
            b.add(p+"recent_close_path", "UNAVAILABLE", None)
        volume = captured.volume_by_symbol.get(row.symbol)
        b.add(p+"volume_behavior", "PROXY",
              volume[2] if volume and volume[:2] == (receipt.get("bar_cutoff_venue_ms"), view.as_of_ms) else None)
        b.add(p+"true_orderflow", "UNAVAILABLE", None)
    if scope == "MARKET":
        dist = view.structure_distribution
        for key in ("up_symbols", "down_symbols", "range_symbols", "transition_symbols", "unavailable_symbols"):
            b.num("breadth."+key, "CERTIFIED_DERIVED", getattr(dist, key))
    if scope == "CANDIDATE":
        _require(event is not None and card is not None and event.source_card_id == snapshot_id
                 and card["card_id"] == snapshot_id and event.symbol == symbol
                 and event.source_publication_sha256 == view.source_publication_sha256
                 and event.market_status == status, "EVENT_BINDING")
        causal = build_causal_advisory_context(event, card=card, market_context=context)
        for key, value in build_authoritative_numbers(event, card=card, market_context=context).items():
            b.num("candidate."+key, "CERTIFIED_DERIVED", value)
        b.add("candidate.direction", "CERTIFIED_DERIVED", causal["trigger_geometry"]["direction"])
        b.add("candidate.trigger_confirmed", "CERTIFIED_DERIVED", causal["trigger_geometry"]["trigger_confirmed"])
        for key in ("fee_bps", "slippage_bps"):
            b.num("candidate."+key, "CERTIFIED_DERIVED", causal["fees_and_costs"][key])
    for key, value in KNOWLEDGE:
        b.add("knowledge."+key, "KNOWLEDGE", value)
    body = {
        "schema": REQUEST, "snapshot_id": snapshot_id, "scope": scope, "core_status": status, "tier": tier,
        "as_of_ms": view.as_of_ms, "publication": view.source_publication_sha256, "scan": view.source_scan_id,
        "symbols": [r.symbol for r in rows], "evidence": b.evidence, "numeric_dictionary": b.numbers,
        "skill_version": SKILL_VERSION, "skill_sha256": skill_sha256,
        "publication_generation": generation,
        "knowledge_version": KNOWLEDGE_VERSION, "policy_version": POLICY_VERSION,
        "analytical_eligible": status not in {"INVALID", "SOURCE_BLOCKED"},
        "market_execution_eligible": scope != "MARKET" and status == "EXECUTABLE",
        "execution_eligible": False, "event_id": event.event_id if event else None,
    }
    body["visible_limits"] = dict(zip(("summary", "total"), limits(body)))
    body["evidence_digest"] = digest(body)
    body["request_id"] = digest([REQUEST, body["evidence_digest"]])
    body["response"] = {"schema": RESPONSE, **{key: body[key] for key in BINDINGS},
                        **{key: {"text": "中文，不含数值", "refs": ["evidence id"]} if key == "thesis"
                           else [{"text": "中文，不含数值", "refs": ["evidence id"]}] for key in CLAIMS},
                        "numeric_refs": ["numeric_dictionary id"]}
    return EvidenceBundle(encode(body).encode())

def limits(body):
    key = ("STRONG" if body["tier"] == "STRONG" else "MARKET" if body["scope"] == "MARKET" else
           "INSPECTION" if body["scope"] == "INSPECTION" and body["core_status"] != "NO_SETUP" else body["core_status"])
    return LIMITS[key]

def measure_visible_output(payload):
    """Measure model-authored claim text separately from JSON envelope bytes."""
    if type(payload) is not bytes or not payload or len(payload) > 16_384:
        return None
    try:
        result = parse_strict_json(payload)
        if type(result) is not dict:
            return None
        texts = []
        for field in CLAIMS:
            claims = [result.get(field)] if field == "thesis" else result.get(field)
            if type(claims) is not list:
                return None
            for claim in claims:
                if type(claim) is not dict or type(claim.get("text")) is not str:
                    return None
                texts.append(claim["text"])
        visible = "\n".join(texts)
        visible_tokens = estimate_tokens(visible)
        return {
            "visible_output_tokens": visible_tokens,
            "visible_output_chars": sum(len(text) for text in texts),
            "envelope_output_tokens": max(0, estimate_tokens(payload) - visible_tokens),
            "envelope_output_chars": max(0, len(payload.decode("utf-8")) - sum(len(text) for text in texts)),
        }
    except (UnicodeDecodeError, ValueError, TypeError):
        return None


def verify(reply, bundle, *, model, maximum, now_ms):
    body = bundle.body
    _require(body["tier"] in TIER_LIMITS, "ZERO_CALL")
    _require(type(reply) is BackendReply and type(reply.output) is bytes
             and 0 < len(reply.output) <= 16_384 and valid_provider_usage(reply), "REPLY")
    _require(reply.identity_verified is True
             and type(reply.identity_verification_reason) is str and bool(reply.identity_verification_reason)
             and type(reply.execution_provenance) is str and bool(reply.execution_provenance)
             and type(reply.provider_requested) is str and bool(reply.provider_requested)
             and reply.provider_executed == reply.provider_requested
             and reply.model_requested == model and reply.model_executed == model
             and valid_model(reply.model_executed)
             and reply.skill_sha256 == body["skill_sha256"], "PROVIDER_MODEL_UNATTESTED")
    _require(reply.isolation_verified is True, "EXECUTION_ISOLATION_UNVERIFIED")
    if reply.execution_provenance == "FIXTURE":
        _require(reply.identity_verification_reason == "FIXTURE_IDENTITY"
                 and reply.provider_requested == "fixture" and model.startswith("fixture"),
                 "PROVIDER_MODEL_UNATTESTED")
    else:
        _require(reply.execution_provenance == "HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35"
                 and reply.input_tokens_scope == "HERMES_SESSION"
                 and reply.output_tokens_scope == "HERMES_SESSION"
                 and type(reply.run_id) is str and reply.run_id.startswith("run_")
                 and type(reply.physical_session_id) is str and reply.physical_session_id == reply.run_id
                 and type(reply.events_sha256) is str and _SHA.fullmatch(reply.events_sha256)
                 and reply.tool_call_count == 0 and reply.approval_event_count == 0,
                 "EXECUTION_ISOLATION_UNVERIFIED")
        _require(reply.auxiliary_accounting_status in {
            "FINAL", "PENDING_AT_OBSERVATION", "DERIVED_OR_UNAVAILABLE", "UNAVAILABLE",
        }, "AUXILIARY_ACCOUNTING_STATUS")
    measured = measure_visible_output(reply.output)
    _require(measured is not None, "OUTPUT_JSON")
    _require(reply.visible_output_tokens in (None, measured["visible_output_tokens"])
             and reply.visible_output_chars in (None, measured["visible_output_chars"])
             and reply.envelope_output_tokens in (None, measured["envelope_output_tokens"])
             and reply.envelope_output_chars in (None, measured["envelope_output_chars"]), "OUTPUT_METRICS_MISMATCH")
    _require(measured["visible_output_tokens"] <= maximum, "VISIBLE_TOKEN_LIMIT")
    _require(measured["envelope_output_tokens"] <= JSON_ENVELOPE_LIMITS[body["tier"]],
             "JSON_ENVELOPE_TOKEN_LIMIT")
    result = parse_strict_json(reply.output)
    # Scope is deterministic request metadata, not a model-authored claim.
    # Recover only an omitted scope; mismatched scope or other bindings still fail.
    if type(result) is dict and "scope" not in result:
        result["scope"] = body["scope"]
    _require(type(result) is dict and set(result) == {"schema", *BINDINGS, *CLAIMS, "numeric_refs"}
             and result["schema"] == RESPONSE and all(result[k] == body[k] for k in BINDINGS), "BINDING")
    summary, total = limits(body)
    texts = []
    used = set()
    omitted_refs = set()
    omitted_claims = []
    # MARKET is a read-only interpretation. An unusable optional claim must
    # not hide an otherwise valid review. Core claims and bindings stay strict.
    optional_fields = {"contradictory_evidence", "conditional_scenarios", "watch_conditions"} if body["scope"] == "MARKET" else set()
    for field in CLAIMS:
        claims = [result[field]] if field == "thesis" else result[field]
        _require(type(claims) is list and len(claims) <= 4, "CLAIMS")
        if field in {"supporting_evidence", "limitations", "conditional_scenarios"}:
            _require(bool(claims), "CLAIMS_REQUIRED")
        accepted = []
        for claim in claims:
            _require(type(claim) is dict and set(claim) == {"text", "refs"}, "CLAIM_SCHEMA")
            text, refs = claim["text"], claim["refs"]
            _require(type(text) is str and 0 < len(text) <= (summary if field == "thesis" else total)
                     and text == text.strip(), "TEXT")
            norm = normalize("NFKC", text)
            _require(not any(regex.search(norm) for regex in (_COMMAND_RE, _SECRET_MARKER, _OVERRIDE_VETO_RE)),
                     "UNSAFE_TEXT")
            _require(redact_untrusted_text(text) == text, "TEXT")
            nonnumeric = re.sub(r"(?i)(?<![A-Za-z0-9])(?:1D|4H|1H|15m|5m)(?![A-Za-z0-9])", "", norm)
            nonnumeric = _strip_cited_evidence_codes(nonnumeric, refs, body["evidence"])
            # Chinese names of configured chart timeframes are labels, not numerical market facts.
            nonnumeric = re.sub(
                r"(?<!持续)(?<!等待)(?<!过去)(?<!未来)(?<!最近)(?<!连续)"
                r"(?:四小时|一小时|十五分钟|五分钟)(?![后前内外之以]|左右|以上|以下|期间)",
                "", nonnumeric)
            safe_text = (not re.search(r"[0-9]", nonnumeric) and not re.search(r"[%％]", norm)
                     and not _NUMERIC_FACT_RE.search(nonnumeric)
                     and not any(regex.search(norm) for regex in (_FABRICATED_PROB_RE, _QUALIFICATION_PROMOTION_RE))
                     and ((body["core_status"] == "EXECUTABLE" and body["scope"] != "MARKET") or not _positive_status_promotion(norm)))
            _require(type(refs) is list and 1 <= len(refs) <= 5
                     and all(type(r) is str and r in body["evidence"] for r in refs)
                     and len(set(refs)) == len(refs), "EVIDENCE_REF")
            classes = {body["evidence"][r][0] for r in refs}
            if not safe_text and field in optional_fields:
                omitted_claims.append({"field": field, "reason": "UNSAFE_TEXT"})
                omitted_refs.update(refs)
                continue
            _require(safe_text, "UNSAFE_TEXT")
            if field in {"thesis", "supporting_evidence", "contradictory_evidence"}:
                _require(bool(classes & {"DIRECT", "CERTIFIED_DERIVED", "PROXY"}), "NO_OBSERVATION")
            accepted.append(claim)
            used.update(refs)
            texts.append(text)
        if field in optional_fields:
            result[field] = accepted
    refs = result["numeric_refs"]
    _require(type(refs) is list and all(type(r) is str and r in body["numeric_dictionary"] and r in used | omitted_refs for r in refs)
             and len(set(refs)) == len(refs), "NUMERIC_REF")
    refs = [r for r in refs if r in used]
    result["numeric_refs"] = refs
    result["omitted_claims"] = omitted_claims
    rendered_numbers = [body["numeric_dictionary"][r] for r in refs]
    _require(sum(map(len, texts)) + sum(map(len, rendered_numbers)) <= total, "VISIBLE_LIMIT")
    _require(type(now_ms) is int and now_ms >= body["as_of_ms"], "CLOCK")
    return result | {"verified_ms": now_ms, "model_requested": model,
                     "model_executed": reply.model_executed,
                     "provider_requested": reply.provider_requested,
                     "provider_executed": reply.provider_executed,
                     "physical_session_id": reply.physical_session_id,
                     "execution_provenance": reply.execution_provenance,
                     "identity_verified": reply.identity_verified,
                     "identity_verification_reason": reply.identity_verification_reason,
                     "isolation_verified": reply.isolation_verified,
                     "skill_sha256": reply.skill_sha256,
                     "numbers": {r: body["numeric_dictionary"][r] for r in refs}}

def review_lines(result):
    """Display-only projection; numeric values are inserted by deterministic application."""
    contrary = "；".join(c["text"] for c in result["contradictory_evidence"])
    parts = [label + " · " + "；".join(c["text"] for c in result[key])
             for key, label in (("supporting_evidence", "依据"), ("conditional_scenarios", "情景"),
                                ("watch_conditions", "观察条件"), ("limitations", "局限"))
             if result[key]]
    parts += [r + "=" + v for r, v in result["numbers"].items()]
    if result.get("omitted_claims"):
        parts.append("部分附加情景或观点未通过校验，已省略；当前状态以核心规则为准。")
    return result["thesis"]["text"], contrary, result["verified_ms"], "；".join(parts)

def candidate_compat(result, event, account):
    """Existing V2 renderer adapter. Preserve full V3 result separately in the ledger."""
    contrary = [c["text"] for c in result["contradictory_evidence"]]
    failure = [c["text"] for c in result["conditional_scenarios"]]
    if result["tier"] == "STRONG" and not contrary:
        # Existing V2 renderer requires a critique slot. Label absence, not an invented market contradiction.
        contrary = ["本次未列出独立反证，仍需复核证据局限。"]
    return _make_advisory_v2(
        event, account, tier=result["tier"], delivery_label=DELIVERY_LABEL_VERIFIED,
        model_requested=result["model_requested"], model_executed=result["model_executed"],
        now_ms=result["verified_ms"], grounded_thesis=result["thesis"]["text"],
        contradictory_evidence=contrary, uncertainty_notes=[c["text"] for c in result["limitations"]],
        failure_scenarios=failure, conditional_playbook="；".join(
            c["text"] for k in ("supporting_evidence", "watch_conditions") for c in result[k]),
        referenced_numbers=[NumericReferenceV2(r.removeprefix("candidate."), v)
                            for r, v in result["numbers"].items() if r.startswith("candidate.") and r not in {"candidate.fee_bps", "candidate.slippage_bps"}],
        verification_status="VERIFIED", evidence_refs=_source_references(event),
    ).to_json_object()

def stored_candidate(result):
    return result["candidate_v2"] if result.get("schema") == RESPONSE else result

def load_skill(directory):
    """Return the actual SHA-256 of the loaded SKILL.md bytes for request binding."""
    path = Path(directory)
    skill_bytes = (path / "SKILL.md").read_bytes()
    skill = skill_bytes.decode("utf-8")
    contract = parse_strict_json((path / "references/contract.json").read_bytes())
    _require(contract.get("skill_version") == SKILL_VERSION and contract.get("schema") == RESPONSE,
             "SKILL_VERSION")
    _require(len(skill_bytes) <= 8192, "SKILL_SIZE")
    references = [(p.name, p.read_text(encoding="utf-8")) for p in sorted((path / "references").glob("*.md"))]
    _require(references and any(name == "output-contract.md" for name, _ in references), "SKILL_REFERENCES")
    return skill, sha256(skill_bytes).hexdigest()


def _load_default_skill_sha256():
    skill = files("quant_agent_bridge").joinpath("resources", "quant-advisory")
    with as_file(skill) as directory:
        return load_skill(directory)[1]


@dataclass(frozen=True)
class SummaryPatchKey:
    request_id: str
    original_message_id: str
    receive_id: str
    revision: int
    snapshot_id: str
    payload_digest: str

    def __post_init__(self):
        _require(type(self.revision) is int and self.revision >= 2
                 and all(isinstance(v, str) and _SHA.fullmatch(v)
                         for v in (self.request_id, self.snapshot_id, self.payload_digest))
                 and isinstance(self.original_message_id, str) and self.original_message_id.startswith("om_")
                 and isinstance(self.receive_id, str) and self.receive_id.startswith("oc_"), "PATCH_KEY")


def publication_signature(view, cards=None):
    cards = cards or {}
    return {
        r.symbol: [
            _status(r), r.structure_bucket, r.direction, r.daily_tone,
            (cards.get(r.symbol) or {}).get("episode_id")
            if _status(r) in {"WATCH", "EXECUTABLE"} else None,
        ]
        for r in view.rows if r.valid_fact
    }


def plan_publication_review(current, previous=None, *, previous_signature=None, current_signature=None,
                            last_market_tick=None, allow_periodic=True, allow_material=True):
    """Pure producer-side adapter: one aggregate review per new 4H tick or material change.

    The caller persists its watermark and supplies a system principal. No candle
    fan-out, provider call, queue mutation or synthetic human callback is done here.
    """
    now = current_signature if current_signature is not None else publication_signature(current)
    if not now or current.source_publication_sha256 == getattr(previous, "source_publication_sha256", None):
        return ()
    before = publication_signature(previous) if previous is not None else (previous_signature or {})
    changes = (tuple(sorted(s for s in set(now) | set(before) if now.get(s) != before.get(s)))
               if allow_material else ())
    periodic = (last_market_tick is None if previous is None and previous_signature is None
                else last_market_tick is not None and current.tick_ms > last_market_tick)
    periodic = periodic and allow_periodic
    if not (periodic or changes):
        return ()
    statuses = {facts[0] for facts in now.values()}
    status = next((state for state in ("EXECUTABLE", "WATCH", "NO_SETUP", "INVALID")
                   if state in statuses), "SOURCE_BLOCKED")
    conflict = any((facts[1] == "UP" and facts[3] == "DOWN")
                   or (facts[1] == "DOWN" and facts[3] == "UP") for facts in now.values())
    tier = route(scope="MARKET", status=status, material=bool(changes), periodic=periodic,
                 conflict=conflict)
    return ({
        "scope": "MARKET", "tier": tier, "changed_symbols": changes,
        "tick_ms": current.tick_ms, "publication": current.source_publication_sha256,
        "periodic": periodic, "material": bool(changes), "conflict": conflict,
        "trigger": ("PERIODIC_AND_MATERIAL" if periodic and changes else
                    "PERIODIC" if periodic else "MATERIAL"),
    },) if tier != "ZERO" else ()
