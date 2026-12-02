"""Deterministic Opportunity Triage: hard admission vs soft ranking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import re
from typing import Literal

from quant_transport.routes import is_symbol

from .account_context import PositionSnapshotV1
from .collection_planner import completed_end
from .model import digest
from .monitoring_contracts import (
    CODE_PATTERN, DECIMAL_PATTERN, MARKET_STATUSES, SHA256_PATTERN, UTC_PATTERN, MarketStatus,
    utc_milliseconds, utc_timestamp,
)
from .prospective_scorecard import ProspectiveScorecard, ProspectiveSignal

OPPORTUNITY_ASSESSMENT_SCHEMA = "QUANT_OPPORTUNITY_ASSESSMENT_V1"
CANDIDATE_OPPORTUNITY_V2_SCHEMA = "QUANT_CANDIDATE_OPPORTUNITY_V2"
OPPORTUNITY_DISPOSITION_V2_SCHEMA = "QUANT_OPPORTUNITY_DISPOSITION_V2"
CROSS_HORIZON_SELECTION_V2_SCHEMA = "QUANT_CROSS_HORIZON_SELECTION_V2"
HorizonLane = Literal["INTRADAY", "SWING_SHORT", "SWING_MEDIUM"]
HORIZON_LANES: tuple[HorizonLane, ...] = ("INTRADAY", "SWING_SHORT", "SWING_MEDIUM")
OPPOSING_HORIZON_CONFLICT = "OPPOSING_HORIZON_CONFLICT"
OPPOSING_DIRECTION_CONFLICT = "OPPOSING_DIRECTION_CONFLICT"
CONFLICT_TAGS: tuple[str, ...] = (OPPOSING_HORIZON_CONFLICT, OPPOSING_DIRECTION_CONFLICT)
V2_ALLOWED_MARKET_STATUSES: frozenset[str] = frozenset((
    *MARKET_STATUSES,
    "NOT_EVALUATED",
    "SOURCE_BLOCKED",
    "EXPIRED",
    "SKIPPED_OFF_SCHEDULE",
    "SHADOW_EVAL_ERROR",
))
_TERMINAL_LIFECYCLE_STATUSES: frozenset[str] = frozenset({"INVALID", "EXPIRED"})
_SHA = re.compile(SHA256_PATTERN)
_CODE = re.compile(CODE_PATTERN)
_DECIMAL = re.compile(DECIMAL_PATTERN)
_EVIDENCE_REF = re.compile(r"[a-z0-9_]+:[A-Za-z0-9_.:/-]{1,128}")
_STRATEGY_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{1,63}")
_EPISODE_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_LIQUIDITY_BLOCKERS = frozenset({
    "REFERENCE_DEPTH_INSUFFICIENT",
    "QUOTE_DEPTH_INCONSISTENT",
    "MARK_INDEX_BASIS_LIMIT",
})
_DEFAULT_CLUSTER = "CRYPTO_USD_M"


def _dec(value: Decimal | str | int) -> Decimal:
    if type(value) is bool:
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    if isinstance(value, Decimal):
        number = value
    elif type(value) is int:
        number = Decimal(value)
    elif type(value) is str and _DECIMAL.fullmatch(value) is not None:
        number = Decimal(value)
    else:
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    if not number.is_finite():
        raise ValueError("TRIAGE_DECIMAL_INVALID")
    return number


def _text(number: Decimal, quant: Decimal = Decimal("0.000001")) -> str:
    q = number.quantize(quant, rounding=ROUND_HALF_EVEN)
    if q == 0:
        return "0"
    rendered = format(q, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _assessment_digest(data: dict) -> str:
    return digest({k: v for k, v in data.items() if k != "assessment_id"})


@dataclass(frozen=True, slots=True)
class OpportunityTriagePolicy:
    max_source_age_ms: int = 300_000
    max_spread_bps: Decimal = Decimal("50")
    fee_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("5")
    min_rr_net_of_cost: Decimal = Decimal("0")
    require_radar_context: bool = False
    allowed_lanes: tuple[str, ...] = ("PERSONAL_PUBLIC_MARKET_GENUINE", "SYNTHETIC_QA_ONLY")

    def __post_init__(self):
        if type(self.max_source_age_ms) is not int or not 1_000 <= self.max_source_age_ms <= 86_400_000:
            raise ValueError("INVALID_TRIAGE_POLICY")
        if type(self.require_radar_context) is not bool:
            raise ValueError("INVALID_TRIAGE_POLICY")
        if type(self.allowed_lanes) is not tuple or not self.allowed_lanes:
            raise ValueError("INVALID_TRIAGE_POLICY")
        spread = _dec(self.max_spread_bps)
        fee = _dec(self.fee_bps)
        slip = _dec(self.slippage_bps)
        min_rr = _dec(self.min_rr_net_of_cost)
        if spread <= 0 or fee < 0 or slip < 0 or min_rr < 0:
            raise ValueError("INVALID_TRIAGE_POLICY")
        object.__setattr__(self, "max_spread_bps", spread)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "slippage_bps", slip)
        object.__setattr__(self, "min_rr_net_of_cost", min_rr)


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
        if self.sample_id is not None and (type(self.sample_id) is not str or _SHA.fullmatch(self.sample_id) is None):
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
        if (type(self.admission_reasons) is not tuple or not self.admission_reasons
                or any(type(code) is not str or _CODE.fullmatch(code) is None for code in self.admission_reasons)):
            raise ValueError("INVALID_ADMISSION_REASONS")
        if (type(self.evidence_refs) is not tuple or not self.evidence_refs
                or any(type(ref) is not str or _EVIDENCE_REF.fullmatch(ref) is None for ref in self.evidence_refs)):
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
        else:
            if self.rank is not None:
                raise ValueError("REJECTED_CANDIDATE_RANKED")
        expected = _assessment_digest(self.to_json_object())
        if self.assessment_id != expected:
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
    return OpportunityAssessmentV1(**(value | {
        "admission_reasons": tuple(reasons),
        "evidence_refs": tuple(refs),
    }))


def _string(pattern: str) -> dict:
    return {"type": "string", "pattern": f"^(?:{pattern})$"}


def _nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


OPPORTUNITY_ASSESSMENT_V1_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [f.name for f in fields(OpportunityAssessmentV1)],
    "properties": {
        "schema": {"const": OPPORTUNITY_ASSESSMENT_SCHEMA},
        "assessment_id": _string(SHA256_PATTERN),
        "sample_id": _nullable(_string(SHA256_PATTERN)),
        "symbol": _string(r"[A-Z0-9]{2,20}USDT"),
        "tick_utc": _string(UTC_PATTERN),
        "source_card_id": _string(SHA256_PATTERN),
        "market_status": {"enum": list(MARKET_STATUSES)},
        "admitted": {"type": "boolean"},
        "admission_reasons": {"type": "array", "minItems": 1, "items": _string(CODE_PATTERN)},
        "soft_score": _nullable(_string(DECIMAL_PATTERN)),
        "rank": _nullable({"type": "integer", "minimum": 1}),
        "rr_net_of_cost": _nullable(_string(DECIMAL_PATTERN)),
        "evidence_refs": {"type": "array", "minItems": 1, "items": _string(r"[a-z0-9_]+:[A-Za-z0-9_.:/-]{1,128}")},
    },
}


@dataclass(frozen=True, slots=True)
class TriageCandidate:
    card: dict
    market_context: dict | None = None
    relative_strength: Decimal | str | None = None


def _extract_entry_price(plan: Mapping, card: Mapping) -> Decimal | None:
    if plan.get("entry_fill") is not None:
        return _dec(plan["entry_fill"])
    low, high = plan.get("entry_low"), plan.get("entry_high")
    if low is not None and high is not None:
        return (_dec(low) + _dec(high)) / Decimal(2)
    quote = ((card.get("card_context") or {}).get("quote") or {}).get("values") or {}
    bid, ask = quote.get("bidPrice"), quote.get("askPrice")
    if bid is not None and ask is not None:
        return (_dec(bid) + _dec(ask)) / Decimal(2)
    return None


def _extract_tp1(plan: Mapping) -> Decimal | None:
    targets = plan.get("targets") or ()
    for item in targets:
        if isinstance(item, Mapping) and item.get("label") == "TP1" and item.get("price") is not None:
            return _dec(item["price"])
    return None


def _compute_rr_net_of_cost(
    direction: str,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    *,
    fee_bps: Decimal,
    slippage_bps: Decimal,
) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 64
        one_side = (fee_bps + slippage_bps) / Decimal(10_000)
        if direction == "LONG":
            gross_reward = target - entry
            gross_risk = entry - stop
        else:
            gross_reward = entry - target
            gross_risk = stop - entry
        net_reward = gross_reward - (entry + target) * one_side
        net_risk = gross_risk + (entry + stop) * one_side
        if net_risk <= 0:
            raise ValueError("INVALID_NET_RISK")
        return net_reward / net_risk


def _regime_alignment_score(direction: str, card: Mapping, market_context: Mapping | None) -> Decimal:
    regime_1d_4h = None
    if isinstance(market_context, Mapping):
        ctx = market_context.get("context") if "context" in market_context else market_context
        if isinstance(ctx, Mapping):
            features = ctx.get("features")
            if isinstance(features, Mapping):
                reg = features.get("regime")
                if isinstance(reg, Mapping) and reg.get("status") == "OK":
                    regime_1d_4h = (reg.get("values") or {}).get("regime_1d_4h")
    if regime_1d_4h is None:
        fv = card.get("features_view") if isinstance(card.get("features_view"), Mapping) else {}
        reg4 = card.get("current_regime_4h") if isinstance(card.get("current_regime_4h"), Mapping) else fv.get("regime_4h")
        state4 = reg4.get("state") if isinstance(reg4, Mapping) else None
        if state4 in ("UP", "DOWN", "RANGE", "TRANSITION"):
            expected = "UP" if direction == "LONG" else "DOWN"
            opposite = "DOWN" if direction == "LONG" else "UP"
            if state4 == expected:
                return Decimal("0.5")
            if state4 == opposite:
                return Decimal("-0.75")
        return Decimal("0")

    parts = regime_1d_4h.split("|", 1)
    if len(parts) != 2:
        return Decimal("0")
    d1 = parts[0].removeprefix("1D_")
    h4 = parts[1].removeprefix("4H_")
    expected = "UP" if direction == "LONG" else "DOWN"
    opposite = "DOWN" if direction == "LONG" else "UP"
    if d1 == expected and h4 == expected:
        return Decimal("1")
    if h4 == expected and d1 in ("RANGE", "TRANSITION"):
        return Decimal("0.5")
    if d1 == expected and h4 in ("RANGE", "TRANSITION"):
        return Decimal("0.25")
    if d1 == opposite and h4 == opposite:
        return Decimal("-1")
    if h4 == opposite or d1 == opposite:
        return Decimal("-0.5")
    return Decimal("0")


def _position_direction(position: PositionSnapshotV1) -> str:
    if position.side in ("LONG", "SHORT"):
        return position.side
    return "LONG" if Decimal(position.position_qty) > 0 else "SHORT"


def _correlated_exposure_penalty(
    symbol: str,
    direction: str,
    positions: Sequence[PositionSnapshotV1],
    cluster_map: Mapping[str, str] | None,
) -> Decimal:
    if not positions:
        return Decimal("0")
    clusters = cluster_map or {}
    target_cluster = clusters.get(symbol, _DEFAULT_CLUSTER)
    same_symbol_same_dir = False
    same_cluster_same_dir_count = 0
    for pos in positions:
        pos_dir = _position_direction(pos)
        if pos_dir != direction:
            continue
        if pos.symbol == symbol:
            same_symbol_same_dir = True
        if clusters.get(pos.symbol, _DEFAULT_CLUSTER) == target_cluster:
            same_cluster_same_dir_count += 1
    penalty = Decimal(same_cluster_same_dir_count) * Decimal("0.35")
    if same_symbol_same_dir:
        penalty += Decimal("0.50")
    return min(penalty, Decimal("2"))


def _make_assessment(
    *,
    sample_id: str | None,
    symbol: str,
    tick_utc: str,
    source_card_id: str,
    market_status: MarketStatus,
    admitted: bool,
    admission_reasons: tuple[str, ...],
    soft_score: str | None,
    rank: int | None,
    rr_net_of_cost: str | None,
    evidence_refs: tuple[str, ...],
) -> OpportunityAssessmentV1:
    payload = {
        "schema": OPPORTUNITY_ASSESSMENT_SCHEMA,
        "sample_id": sample_id,
        "symbol": symbol,
        "tick_utc": tick_utc,
        "source_card_id": source_card_id,
        "market_status": market_status,
        "admitted": admitted,
        "admission_reasons": list(admission_reasons),
        "soft_score": soft_score,
        "rank": rank,
        "rr_net_of_cost": rr_net_of_cost,
        "evidence_refs": list(evidence_refs),
    }
    return OpportunityAssessmentV1(
        assessment_id=_assessment_digest(payload),
        sample_id=sample_id,
        symbol=symbol,
        tick_utc=tick_utc,
        source_card_id=source_card_id,
        market_status=market_status,
        admitted=admitted,
        admission_reasons=admission_reasons,
        soft_score=soft_score,
        rank=rank,
        rr_net_of_cost=rr_net_of_cost,
        evidence_refs=evidence_refs,
    )


def _evaluate_triage_row(
    item: TriageCandidate,
    *,
    tick_ms: int,
    tick_utc: str,
    now_ms: int,
    policy: OpportunityTriagePolicy,
    positions: Sequence[PositionSnapshotV1],
    cluster_map: Mapping[str, str] | None,
    allow_extended_statuses: bool = False,
) -> dict:
    card = item.card
    if type(card) is not dict:
        raise ValueError("INVALID_TRIAGE_CARD")
    symbol = card.get("symbol")
    card_id = card.get("card_id")
    market_status = card.get("market_status")
    if not is_symbol(symbol) or type(card_id) is not str or _SHA.fullmatch(card_id) is None:
        raise ValueError("INVALID_TRIAGE_CARD_IDENTITY")
    allowed_statuses = V2_ALLOWED_MARKET_STATUSES if allow_extended_statuses else MARKET_STATUSES
    if market_status not in allowed_statuses:
        raise ValueError("INVALID_TRIAGE_CARD_STATUS")

    receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
    episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
    plan = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
    reasons_raw = card.get("reasons") or ()
    card_reasons = {r for r in reasons_raw if type(r) is str}

    sample_id = None
    try:
        sig = ProspectiveSignal.from_card(card, tick_ms)
        if sig is not None:
            sample_id = sig.sample_id
    except ValueError:
        sample_id = None

    refs = [f"card:{card_id}"]
    episode_id = card.get("episode_id") or episode.get("episode_id")
    if type(episode_id) is str and _SHA.fullmatch(episode_id):
        refs.append(f"episode:{episode_id}")
    pub_sha = receipt.get("source_publication_sha256")
    if type(pub_sha) is str and _SHA.fullmatch(pub_sha) is not None:
        refs.append(f"pub:{pub_sha}")
    if sample_id is not None:
        refs.append(f"sample:{sample_id}")
    ctx_obj = None
    if isinstance(item.market_context, Mapping):
        ctx_obj = item.market_context.get("context") if "context" in item.market_context else item.market_context
        if isinstance(ctx_obj, Mapping) and type(ctx_obj.get("source_sha")) is str and _SHA.fullmatch(ctx_obj["source_sha"]):
            refs.append(f"ctx:{ctx_obj['source_sha']}")

    hard_failures: list[str] = []

    # 1. Source validity
    evaluated_ms = card.get("evaluated_ms")
    published_ms = receipt.get("source_published_venue_ms")
    cutoff_ms = receipt.get("bar_cutoff_venue_ms")
    lane = card.get("evidence")
    if (card.get("strategy_evaluated") is not True
            or type(pub_sha) is not str or _SHA.fullmatch(pub_sha) is None
            or type(evaluated_ms) is not int or type(published_ms) is not int or type(cutoff_ms) is not int
            or not 0 < cutoff_ms <= published_ms <= evaluated_ms
            or completed_end("5m", cutoff_ms) != tick_ms
            or lane not in policy.allowed_lanes):
        hard_failures.append("INVALID_SOURCE_PROVENANCE")

    # 2. Freshness
    if type(published_ms) is int:
        age_ms = now_ms - published_ms
        if age_ms < 0 or age_ms > policy.max_source_age_ms:
            hard_failures.append("SOURCE_STALE")
    expires_ms = episode.get("expires_at_ms")
    if type(expires_ms) is int and now_ms >= expires_ms:
        hard_failures.append("EPISODE_EXPIRED")

    # 3. Eligibility (NO_SETUP / INVALID are never admitted)
    if market_status not in ("WATCH", "EXECUTABLE"):
        hard_failures.append("STATUS_NOT_ELIGIBLE")
    direction = plan.get("direction") or episode.get("direction")
    if direction not in ("LONG", "SHORT"):
        hard_failures.append("MISSING_DIRECTION")

    # 4. Valid invalidation level & defensible strategy target
    entry = stop = target = rr_net = None
    try:
        entry = _extract_entry_price(plan, card)
        stop = _dec(plan["hard_stop"]) if plan.get("hard_stop") is not None else None
        target = _extract_tp1(plan)
    except (ValueError, InvalidOperation):
        hard_failures.append("INVALID_PLAN_LEVELS")

    if entry is None or entry <= 0 or stop is None or stop <= 0:
        hard_failures.append("MISSING_OR_INVALID_INVALIDATION")
    elif direction == "LONG" and not stop < entry:
        hard_failures.append("INVALID_INVALIDATION_ORDER")
    elif direction == "SHORT" and not stop > entry:
        hard_failures.append("INVALID_INVALIDATION_ORDER")

    if target is None or target <= 0:
        hard_failures.append("MISSING_DEFENSIBLE_TARGET")
    elif entry is not None and direction == "LONG" and not target > entry:
        hard_failures.append("INVALID_TARGET_ORDER")
    elif entry is not None and direction == "SHORT" and not target < entry:
        hard_failures.append("INVALID_TARGET_ORDER")

    # 5. Liquidity & completeness
    quote = ((card.get("card_context") or {}).get("quote") or {}).get("values") or {}
    bid_raw, ask_raw = quote.get("bidPrice"), quote.get("askPrice")
    try:
        bid = _dec(bid_raw) if bid_raw is not None else None
        ask = _dec(ask_raw) if ask_raw is not None else None
    except (ValueError, InvalidOperation):
        bid = ask = None
    if bid is None or ask is None or bid <= 0 or ask < bid:
        hard_failures.append("LIQUIDITY_QUOTE_MISSING")
    else:
        with localcontext() as ctx:
            ctx.prec = 64
            spread_bps = (ask - bid) / ((ask + bid) / Decimal(2)) * Decimal(10_000)
        if spread_bps > policy.max_spread_bps:
            hard_failures.append("SPREAD_EXCEEDS_LIMIT")
    if card_reasons & _LIQUIDITY_BLOCKERS:
        hard_failures.append("LIQUIDITY_DEPTH_BLOCKED")
    if policy.require_radar_context:
        if not isinstance(ctx_obj, Mapping) or ctx_obj.get("context_status") == "UNAVAILABLE":
            hard_failures.append("RADAR_CONTEXT_UNAVAILABLE")

    # Compute cost-adjusted R:R when levels are valid
    if (entry is not None and stop is not None and target is not None
            and direction in ("LONG", "SHORT")
            and ((direction == "LONG" and stop < entry < target)
                 or (direction == "SHORT" and target < entry < stop))):
        fee_bps = policy.fee_bps
        if plan.get("fee_rate_each_side") is not None:
            try:
                fee_bps = max(fee_bps, _dec(plan["fee_rate_each_side"]) * Decimal(10_000))
            except (ValueError, InvalidOperation):
                pass
        rr_net = _compute_rr_net_of_cost(
            direction, entry, stop, target, fee_bps=fee_bps, slippage_bps=policy.slippage_bps,
        )
        if rr_net <= policy.min_rr_net_of_cost:
            hard_failures.append("RR_NET_OF_COST_INSUFFICIENT")

    admitted = not hard_failures
    soft_score_val = None
    if admitted:
        with localcontext() as ctx:
            ctx.prec = 64
            rr_component = min(rr_net, Decimal("5")) * Decimal("1.0")
            rs_component = Decimal("0")
            if item.relative_strength is not None:
                rs_val = _dec(item.relative_strength)
                rs_component = max(Decimal("-1"), min(Decimal("1"), rs_val)) * Decimal("0.5")
            regime_component = _regime_alignment_score(direction, card, item.market_context) * Decimal("0.75")
            corr_penalty = _correlated_exposure_penalty(symbol, direction, positions, cluster_map)
            # Preserve market_status untouched; slight preference for EXECUTABLE in rank order.
            status_tie = Decimal("0.10") if market_status == "EXECUTABLE" else Decimal("0")
            soft_score_val = rr_component + rs_component + regime_component - corr_penalty + status_tie

    episode_state = card.get("episode_state") or episode.get("state")
    plan_fingerprint = (
        direction if direction in ("LONG", "SHORT") else None,
        str(entry) if entry is not None else None,
        str(stop) if stop is not None else None,
        str(target) if target is not None else None,
    )
    return {
        "sample_id": sample_id,
        "symbol": symbol,
        "tick_utc": tick_utc,
        "source_card_id": card_id,
        "source_publication_sha256": pub_sha,
        "episode_id": episode_id,
        "episode_state": episode_state if type(episode_state) is str else None,
        "direction": direction if direction in ("LONG", "SHORT") else None,
        "evaluated_ms": evaluated_ms if type(evaluated_ms) is int else None,
        "published_ms": published_ms if type(published_ms) is int else None,
        "cutoff_ms": cutoff_ms if type(cutoff_ms) is int else None,
        "plan_fingerprint": plan_fingerprint,
        "market_status": market_status,
        "admitted": admitted,
        "admission_reasons": ("ADMITTED",) if admitted else tuple(dict.fromkeys(hard_failures)),
        "soft_score_val": soft_score_val,
        "rr_net_val": rr_net,
        "evidence_refs": tuple(refs),
    }


def triage_opportunities(
    candidates: Sequence[TriageCandidate | dict],
    *,
    tick_ms: int,
    now_ms: int,
    policy: OpportunityTriagePolicy = OpportunityTriagePolicy(),
    positions: Sequence[PositionSnapshotV1] = (),
    cluster_map: Mapping[str, str] | None = None,
    scorecard: ProspectiveScorecard | None = None,
) -> tuple[OpportunityAssessmentV1, ...]:
    """Evaluate candidates via separated hard admission and soft ranking.

    When `scorecard` is provided, all eligible prospective WATCH/EXECUTABLE cards
    are preserved in `prospective_signals_and_outcomes` BEFORE triage filtering.
    Ranking never promotes NO_SETUP or WATCH to EXECUTABLE.
    """
    tick_utc = utc_timestamp(tick_ms)
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("INVALID_TRIAGE_CLOCK")
    normalized = tuple(
        item if isinstance(item, TriageCandidate) else TriageCandidate(card=item)
        for item in candidates
    )

    if scorecard is not None:
        scorecard.capture_cards([item.card for item in normalized], tick_ms=tick_ms)

    evaluated = [
        _evaluate_triage_row(
            item,
            tick_ms=tick_ms,
            tick_utc=tick_utc,
            now_ms=now_ms,
            policy=policy,
            positions=positions,
            cluster_map=cluster_map,
        )
        for item in normalized
    ]

    admitted_rows = [row for row in evaluated if row["admitted"]]
    admitted_rows.sort(
        key=lambda row: (
            -row["soft_score_val"],
            0 if row["market_status"] == "EXECUTABLE" else 1,
            row["symbol"],
            row["source_card_id"],
        )
    )
    rank_by_card = {row["source_card_id"]: idx for idx, row in enumerate(admitted_rows, start=1)}

    results: list[OpportunityAssessmentV1] = []
    # Return admitted ranked first (rank 1..N), followed by rejected in deterministic order.
    ordered = admitted_rows + [row for row in evaluated if not row["admitted"]]
    for row in ordered:
        rank = rank_by_card.get(row["source_card_id"]) if row["admitted"] else None
        results.append(_make_assessment(
            sample_id=row["sample_id"],
            symbol=row["symbol"],
            tick_utc=row["tick_utc"],
            source_card_id=row["source_card_id"],
            market_status=row["market_status"],
            admitted=row["admitted"],
            admission_reasons=row["admission_reasons"],
            soft_score=_text(row["soft_score_val"]) if row["soft_score_val"] is not None else None,
            rank=rank,
            rr_net_of_cost=_text(row["rr_net_val"]) if row["rr_net_val"] is not None else None,
            evidence_refs=row["evidence_refs"],
        ))
    return tuple(results)


# ---------------------------------------------------------------------------
# CandidateOpportunityV2: Cross-Horizon Identity, Deduplication & Conflicts
# ---------------------------------------------------------------------------


def candidate_opportunity_v2_id(
    *,
    strategy_id: str,
    horizon_lane: HorizonLane,
    symbol: str,
    direction: Literal["LONG", "SHORT"],
    episode_id: str,
    source_publication_sha256: str,
) -> str:
    """Deterministic SHA-256 identity digest for CandidateOpportunityV2."""
    return digest([
        CANDIDATE_OPPORTUNITY_V2_SCHEMA,
        "IDENTITY",
        strategy_id,
        horizon_lane,
        symbol,
        direction,
        episode_id,
        source_publication_sha256,
    ])


def candidate_episode_dedupe_key(
    *,
    strategy_id: str,
    horizon_lane: HorizonLane,
    symbol: str,
    direction: Literal["LONG", "SHORT"],
    episode_id: str,
) -> str:
    """Deterministic key collapsing same-mechanism / same-episode repeats."""
    return digest([
        CANDIDATE_OPPORTUNITY_V2_SCHEMA,
        "EPISODE_DEDUPE",
        strategy_id,
        horizon_lane,
        symbol,
        direction,
        episode_id,
    ])


@dataclass(frozen=True, slots=True)
class CandidateOpportunityV2:
    """Versioned cross-horizon opportunity with explicit conflict linkage.

    Never fabricates win probabilities or confidence percentages, and never
    mutates legacy Core `market_status` enums.
    """

    opportunity_id: str
    episode_dedupe_key: str
    strategy_id: str
    horizon_lane: HorizonLane
    symbol: str
    direction: Literal["LONG", "SHORT"]
    episode_id: str
    source_publication_sha256: str
    source_card_id: str
    tick_utc: str
    market_status: MarketStatus
    admitted: bool
    admission_reasons: tuple[str, ...]
    soft_score: str | None
    rank: int | None
    rr_net_of_cost: str | None
    conflict_tags: tuple[str, ...]
    conflicting_opportunity_ids: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    sample_id: str | None = None
    schema: Literal["QUANT_CANDIDATE_OPPORTUNITY_V2"] = CANDIDATE_OPPORTUNITY_V2_SCHEMA

    def __post_init__(self):
        if self.schema != CANDIDATE_OPPORTUNITY_V2_SCHEMA:
            raise ValueError("INVALID_OPPORTUNITY_V2_SCHEMA")
        if type(self.strategy_id) is not str or _STRATEGY_ID_RE.fullmatch(self.strategy_id) is None:
            raise ValueError("INVALID_STRATEGY_ID")
        if type(self.horizon_lane) is not str or self.horizon_lane not in HORIZON_LANES:
            raise ValueError("INVALID_HORIZON_LANE")
        if not is_symbol(self.symbol):
            raise ValueError("INVALID_OPPORTUNITY_SYMBOL")
        if self.direction not in ("LONG", "SHORT"):
            raise ValueError("INVALID_OPPORTUNITY_DIRECTION")
        if type(self.episode_id) is not str or _EPISODE_ID_RE.fullmatch(self.episode_id) is None:
            raise ValueError("INVALID_EPISODE_ID")
        if type(self.source_publication_sha256) is not str or _SHA.fullmatch(self.source_publication_sha256) is None:
            raise ValueError("INVALID_SOURCE_PUBLICATION_SHA256")
        if type(self.source_card_id) is not str or _SHA.fullmatch(self.source_card_id) is None:
            raise ValueError("INVALID_SOURCE_CARD_ID")
        if self.sample_id is not None and (type(self.sample_id) is not str or _SHA.fullmatch(self.sample_id) is None):
            raise ValueError("INVALID_SAMPLE_ID")
        utc_milliseconds(self.tick_utc)
        if self.market_status not in MARKET_STATUSES:
            raise ValueError("INVALID_MARKET_STATUS")
        if type(self.admitted) is not bool:
            raise ValueError("INVALID_ADMITTED_FLAG")
        if (type(self.admission_reasons) is not tuple or not self.admission_reasons
                or any(type(code) is not str or _CODE.fullmatch(code) is None for code in self.admission_reasons)):
            raise ValueError("INVALID_ADMISSION_REASONS")
        if (type(self.evidence_refs) is not tuple or not self.evidence_refs
                or any(type(ref) is not str or _EVIDENCE_REF.fullmatch(ref) is None for ref in self.evidence_refs)):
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
        else:
            if self.rank is not None:
                raise ValueError("REJECTED_CANDIDATE_RANKED")
        if (type(self.conflict_tags) is not tuple
                or any(type(tag) is not str or tag not in CONFLICT_TAGS for tag in self.conflict_tags)
                or len(set(self.conflict_tags)) != len(self.conflict_tags)):
            raise ValueError("INVALID_CONFLICT_TAGS")
        if (type(self.conflicting_opportunity_ids) is not tuple
                or any(type(cid) is not str or _SHA.fullmatch(cid) is None for cid in self.conflicting_opportunity_ids)
                or len(set(self.conflicting_opportunity_ids)) != len(self.conflicting_opportunity_ids)
                or self.opportunity_id in self.conflicting_opportunity_ids):
            raise ValueError("INVALID_CONFLICTING_OPPORTUNITY_IDS")
        if bool(self.conflict_tags) != bool(self.conflicting_opportunity_ids):
            raise ValueError("CONFLICT_TAG_LINKAGE_MISMATCH")

        expected_id = candidate_opportunity_v2_id(
            strategy_id=self.strategy_id,
            horizon_lane=self.horizon_lane,
            symbol=self.symbol,
            direction=self.direction,
            episode_id=self.episode_id,
            source_publication_sha256=self.source_publication_sha256,
        )
        if self.opportunity_id != expected_id:
            raise ValueError("OPPORTUNITY_V2_ID_MISMATCH")
        expected_dedupe = candidate_episode_dedupe_key(
            strategy_id=self.strategy_id,
            horizon_lane=self.horizon_lane,
            symbol=self.symbol,
            direction=self.direction,
            episode_id=self.episode_id,
        )
        if self.episode_dedupe_key != expected_dedupe:
            raise ValueError("OPPORTUNITY_V2_DEDUPE_KEY_MISMATCH")

    def advisory_assessment(self) -> OpportunityAssessmentV1:
        """Project the existing ranked facts into the Hermes V2 assessment contract."""
        return _make_assessment(
            sample_id=self.sample_id,
            symbol=self.symbol,
            tick_utc=self.tick_utc,
            source_card_id=self.source_card_id,
            market_status=self.market_status,
            admitted=self.admitted,
            admission_reasons=self.admission_reasons,
            soft_score=self.soft_score,
            rank=self.rank,
            rr_net_of_cost=self.rr_net_of_cost,
            evidence_refs=self.evidence_refs,
        )

    @property
    def identity_tuple(self) -> tuple[str, HorizonLane, str, Literal["LONG", "SHORT"], str, str]:
        return (
            self.strategy_id,
            self.horizon_lane,
            self.symbol,
            self.direction,
            self.episode_id,
            self.source_publication_sha256,
        )

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["admission_reasons"] = list(self.admission_reasons)
        data["conflict_tags"] = list(self.conflict_tags)
        data["conflicting_opportunity_ids"] = list(self.conflicting_opportunity_ids)
        data["evidence_refs"] = list(self.evidence_refs)
        return data


def validate_candidate_opportunity_v2(value: object) -> CandidateOpportunityV2:
    expected_keys = {f.name for f in fields(CandidateOpportunityV2)}
    if type(value) is not dict or value.keys() != expected_keys:
        raise ValueError("INVALID_OPPORTUNITY_V2_FIELDS")
    for list_key in ("admission_reasons", "conflict_tags", "conflicting_opportunity_ids", "evidence_refs"):
        if type(value[list_key]) is not list:
            raise ValueError("INVALID_OPPORTUNITY_V2_LISTS")
    return CandidateOpportunityV2(**(value | {
        "admission_reasons": tuple(value["admission_reasons"]),
        "conflict_tags": tuple(value["conflict_tags"]),
        "conflicting_opportunity_ids": tuple(value["conflicting_opportunity_ids"]),
        "evidence_refs": tuple(value["evidence_refs"]),
    }))


CANDIDATE_OPPORTUNITY_V2_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [f.name for f in fields(CandidateOpportunityV2)],
    "properties": {
        "schema": {"const": CANDIDATE_OPPORTUNITY_V2_SCHEMA},
        "opportunity_id": _string(SHA256_PATTERN),
        "episode_dedupe_key": _string(SHA256_PATTERN),
        "strategy_id": _string(r"[A-Za-z][A-Za-z0-9_.:-]{1,63}"),
        "horizon_lane": {"enum": list(HORIZON_LANES)},
        "symbol": _string(r"[A-Z0-9]{2,20}USDT"),
        "direction": {"enum": ["LONG", "SHORT"]},
        "episode_id": _string(r"[A-Za-z0-9_.:-]{1,128}"),
        "source_publication_sha256": _string(SHA256_PATTERN),
        "source_card_id": _string(SHA256_PATTERN),
        "tick_utc": _string(UTC_PATTERN),
        "market_status": {"enum": list(MARKET_STATUSES)},
        "admitted": {"type": "boolean"},
        "admission_reasons": {"type": "array", "minItems": 1, "items": _string(CODE_PATTERN)},
        "soft_score": _nullable(_string(DECIMAL_PATTERN)),
        "rank": _nullable({"type": "integer", "minimum": 1}),
        "rr_net_of_cost": _nullable(_string(DECIMAL_PATTERN)),
        "conflict_tags": {"type": "array", "uniqueItems": True, "items": {"enum": list(CONFLICT_TAGS)}},
        "conflicting_opportunity_ids": {"type": "array", "uniqueItems": True, "items": _string(SHA256_PATTERN)},
        "evidence_refs": {"type": "array", "minItems": 1, "items": _string(r"[a-z0-9_]+:[A-Za-z0-9_.:/-]{1,128}")},
        "sample_id": _nullable(_string(SHA256_PATTERN)),
    },
}


@dataclass(frozen=True, slots=True)
class TriageCandidateV2:
    card: dict
    strategy_id: str
    horizon_lane: HorizonLane
    market_context: dict | None = None
    relative_strength: Decimal | str | None = None

    def __post_init__(self):
        if type(self.card) is not dict:
            raise ValueError("INVALID_TRIAGE_CARD")
        if type(self.strategy_id) is not str or _STRATEGY_ID_RE.fullmatch(self.strategy_id) is None:
            raise ValueError("INVALID_STRATEGY_ID")
        if type(self.horizon_lane) is not str or self.horizon_lane not in HORIZON_LANES:
            raise ValueError("INVALID_HORIZON_LANE")


@dataclass(frozen=True, slots=True)
class OpportunityDispositionV2:
    """All-opportunity disposition record (admitted OR rejected, including NO_SETUP/terminal/warmup)."""

    disposition_id: str
    strategy_id: str
    horizon_lane: HorizonLane
    symbol: str
    source_card_id: str
    tick_utc: str
    market_status: str
    disposition_status: Literal["ADMITTED", "REJECTED"]
    admitted: bool
    reasons: tuple[str, ...]
    evaluated_ms: int | None
    opportunity_id: str | None = None
    direction: Literal["LONG", "SHORT"] | None = None
    episode_id: str | None = None
    source_publication_sha256: str | None = None
    evidence_refs: tuple[str, ...] = ()
    sample_id: str | None = None
    schema: Literal["QUANT_OPPORTUNITY_DISPOSITION_V2"] = OPPORTUNITY_DISPOSITION_V2_SCHEMA

    def __post_init__(self):
        if self.schema != OPPORTUNITY_DISPOSITION_V2_SCHEMA:
            raise ValueError("INVALID_DISPOSITION_V2_SCHEMA")
        if type(self.disposition_id) is not str or _SHA.fullmatch(self.disposition_id) is None:
            raise ValueError("INVALID_DISPOSITION_ID")
        if type(self.strategy_id) is not str or _STRATEGY_ID_RE.fullmatch(self.strategy_id) is None:
            raise ValueError("INVALID_STRATEGY_ID")
        if type(self.horizon_lane) is not str or self.horizon_lane not in HORIZON_LANES:
            raise ValueError("INVALID_HORIZON_LANE")
        if not is_symbol(self.symbol):
            raise ValueError("INVALID_DISPOSITION_SYMBOL")
        if type(self.source_card_id) is not str or _SHA.fullmatch(self.source_card_id) is None:
            raise ValueError("INVALID_SOURCE_CARD_ID")
        utc_milliseconds(self.tick_utc)
        if self.market_status not in V2_ALLOWED_MARKET_STATUSES:
            raise ValueError("INVALID_MARKET_STATUS")
        if self.disposition_status not in ("ADMITTED", "REJECTED") or type(self.admitted) is not bool:
            raise ValueError("INVALID_DISPOSITION_STATUS")
        if (self.disposition_status == "ADMITTED") != self.admitted:
            raise ValueError("DISPOSITION_STATUS_FLAG_MISMATCH")
        if (type(self.reasons) is not tuple or not self.reasons
                or any(type(code) is not str or _CODE.fullmatch(code) is None for code in self.reasons)):
            raise ValueError("INVALID_DISPOSITION_REASONS")
        if self.admitted and self.opportunity_id is None:
            raise ValueError("ADMITTED_DISPOSITION_REQUIRES_OPPORTUNITY_ID")
        if self.opportunity_id is not None and (type(self.opportunity_id) is not str or _SHA.fullmatch(self.opportunity_id) is None):
            raise ValueError("INVALID_OPPORTUNITY_ID")

    def to_json_object(self) -> dict:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        data["evidence_refs"] = list(self.evidence_refs)
        return data


@dataclass(frozen=True, slots=True)
class CrossHorizonSelectionV2:
    tick_utc: str
    opportunities: tuple[CandidateOpportunityV2, ...]
    deduplicated_count: int
    deduplicated_opportunity_ids: tuple[str, ...]
    conflict_pairs: tuple[tuple[str, str], ...]
    dispositions: tuple[OpportunityDispositionV2, ...] = ()
    schema: Literal["QUANT_CROSS_HORIZON_SELECTION_V2"] = CROSS_HORIZON_SELECTION_V2_SCHEMA

    def to_json_object(self) -> dict:
        return {
            "schema": self.schema,
            "tick_utc": self.tick_utc,
            "opportunities": [item.to_json_object() for item in self.opportunities],
            "dispositions": [item.to_json_object() for item in self.dispositions],
            "deduplicated_count": self.deduplicated_count,
            "deduplicated_opportunity_ids": list(self.deduplicated_opportunity_ids),
            "conflict_pairs": [list(pair) for pair in self.conflict_pairs],
        }


def _normalize_v2_candidate(item: TriageCandidateV2 | TriageCandidate | dict) -> TriageCandidateV2:
    if isinstance(item, TriageCandidateV2):
        return item
    if isinstance(item, TriageCandidate):
        card = item.card
        market_context = item.market_context
        relative_strength = item.relative_strength
    elif type(item) is dict:
        card = item
        market_context = None
        relative_strength = None
    else:
        raise ValueError("INVALID_TRIAGE_CANDIDATE_V2")
    if type(card) is not dict:
        raise ValueError("INVALID_TRIAGE_CARD")
    episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
    strategy_id = card.get("strategy_id") or card.get("strategy")
    horizon_lane = card.get("horizon_lane") or episode.get("horizon_lane")
    return TriageCandidateV2(
        card=card,
        strategy_id=strategy_id,
        horizon_lane=horizon_lane,
        market_context=market_context,
        relative_strength=relative_strength,
    )


def _is_terminal_lifecycle_row(row: dict) -> bool:
    return (
        row["market_status"] in _TERMINAL_LIFECYCLE_STATUSES
        or row.get("episode_state") in _TERMINAL_LIFECYCLE_STATUSES
        or "EPISODE_EXPIRED" in row["admission_reasons"]
    )


def _resolve_episode_group(group: list[dict]) -> tuple[dict, list[dict]]:
    """Resolve lifecycle records for one episode so latest disposition always controls.

    - Terminal/invalidated/expired episodes can NEVER be resurrected by a stale WATCH/EXECUTABLE.
    - Conflicting chronology (e.g., active status after terminal status, or source timestamp
      regression, or opposing directions on the same episode_id) fails closed.
    - Ambiguous equal-timestamp contradictory states at the latest `evaluated_ms` fail closed.
    """
    if len(group) == 1:
        return group[0], []

    def _row_sort_desc(row: dict) -> tuple:
        ev = row["evaluated_ms"] if type(row["evaluated_ms"]) is int else -1
        pub = row["source_publication_sha256"] or ""
        return (-ev, pub, row["source_card_id"])

    ordered_desc = sorted(group, key=_row_sort_desc)
    latest_candidate = ordered_desc[0]
    dropped = ordered_desc[1:]

    def _fail_closed(reason_code: str) -> tuple[dict, list[dict]]:
        existing_reasons = tuple(r for r in latest_candidate["admission_reasons"] if r != "ADMITTED")
        failed = dict(latest_candidate)
        failed["admitted"] = False
        failed["soft_score_val"] = None
        failed["admission_reasons"] = tuple(dict.fromkeys((reason_code, *existing_reasons)))
        return failed, dropped

    # 1. Invalid or missing evaluation timestamps inside a multi-record lifecycle group fail closed.
    if any(type(row["evaluated_ms"]) is not int or row["evaluated_ms"] <= 0 for row in group):
        return _fail_closed("CONFLICTING_EPISODE_CHRONOLOGY")

    # 2. Contradictory directions on the exact same episode_id fail closed.
    directions = {row["direction"] for row in group if row["direction"] in ("LONG", "SHORT")}
    if len(directions) > 1:
        return _fail_closed("EPISODE_DIRECTION_CONTRADICTION")

    # 3. Check chronology consistency in ascending evaluated_ms order:
    #    - No active WATCH/EXECUTABLE after an earlier terminal INVALID/EXPIRED disposition.
    #    - No source publication / bar cutoff regression as evaluated_ms advances.
    ordered_asc = sorted(group, key=lambda r: (r["evaluated_ms"], r["source_card_id"]))
    earliest_terminal_ms: int | None = None
    prev_eval_ms: int | None = None
    prev_pub_ms: int | None = None
    prev_cutoff_ms: int | None = None
    for row in ordered_asc:
        ev = row["evaluated_ms"]
        if _is_terminal_lifecycle_row(row):
            if earliest_terminal_ms is None:
                earliest_terminal_ms = ev
        elif row["market_status"] in ("WATCH", "EXECUTABLE") and earliest_terminal_ms is not None and ev > earliest_terminal_ms:
            return _fail_closed("CONFLICTING_EPISODE_CHRONOLOGY")
        pub_ms = row["published_ms"]
        cut_ms = row["cutoff_ms"]
        if prev_eval_ms is not None and ev > prev_eval_ms:
            if (prev_pub_ms is not None and type(pub_ms) is int and pub_ms < prev_pub_ms) or (
                prev_cutoff_ms is not None and type(cut_ms) is int and cut_ms < prev_cutoff_ms
            ):
                return _fail_closed("CONFLICTING_EPISODE_CHRONOLOGY")
        if prev_eval_ms is None or ev > prev_eval_ms:
            prev_eval_ms = ev
            prev_pub_ms = pub_ms if type(pub_ms) is int else prev_pub_ms
            prev_cutoff_ms = cut_ms if type(cut_ms) is int else prev_cutoff_ms

    # 4. Ambiguous equal-timestamp contradictory states at the latest evaluated_ms fail closed.
    max_eval = ordered_desc[0]["evaluated_ms"]
    at_max = [row for row in group if row["evaluated_ms"] == max_eval]
    if len(at_max) > 1:
        statuses = {row["market_status"] for row in at_max}
        admitted_flags = {row["admitted"] for row in at_max}
        at_max_dirs = {row["direction"] for row in at_max if row["direction"] is not None}
        at_max_plans = {row["plan_fingerprint"] for row in at_max}
        if len(statuses) > 1 or len(admitted_flags) > 1 or len(at_max_dirs) > 1 or len(at_max_plans) > 1:
            return _fail_closed("AMBIGUOUS_EQUAL_TIMESTAMP_STATE")

    # 5. Latest lifecycle disposition strictly controls.
    return latest_candidate, dropped


def select_cross_horizon_opportunities(
    candidates: Sequence[TriageCandidateV2 | TriageCandidate | dict],
    *,
    tick_ms: int,
    now_ms: int,
    policy: OpportunityTriagePolicy = OpportunityTriagePolicy(),
    positions: Sequence[PositionSnapshotV1] = (),
    cluster_map: Mapping[str, str] | None = None,
    scorecard: ProspectiveScorecard | None = None,
) -> CrossHorizonSelectionV2:
    """Unified cross-horizon opportunity selection with lifecycle resolution and conflict tagging.

    - Separates eligible `CandidateOpportunityV2` construction from all-opportunity
      `OpportunityDispositionV2` records so ordinary `NO_SETUP`, terminal, source-blocked,
      or insufficient-warmup records without direction/episode/plan never abort valid candidates.
    - Resolves same-episode repeats so the latest lifecycle disposition (`evaluated_ms`)
      always wins; terminal (`INVALID`/`EXPIRED`) episodes cannot be resurrected by stale
      `WATCH`/`EXECUTABLE` records, and conflicting chronology or equal-timestamp contradictions
      fail closed.
    - Preserves distinct concurrent horizon opportunities (`INTRADAY` + `SWING_SHORT` + `SWING_MEDIUM`).
    - Explicitly tags same-symbol opposing-direction admitted candidates across horizons with
      `OPPOSING_HORIZON_CONFLICT` and linked conflict opportunity IDs, without fabricating
      win probabilities or confidence percentages.
    """
    tick_utc = utc_timestamp(tick_ms)
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("INVALID_TRIAGE_CLOCK")
    normalized = tuple(_normalize_v2_candidate(item) for item in candidates)

    if scorecard is not None:
        scorecard.capture_cards([item.card for item in normalized], tick_ms=tick_ms)

    evaluated: list[dict] = []
    for item in normalized:
        row = _evaluate_triage_row(
            TriageCandidate(
                card=item.card,
                market_context=item.market_context,
                relative_strength=item.relative_strength,
            ),
            tick_ms=tick_ms,
            tick_utc=tick_utc,
            now_ms=now_ms,
            policy=policy,
            positions=positions,
            cluster_map=cluster_map,
            allow_extended_statuses=True,
        )
        direction = row["direction"]
        episode_id = row["episode_id"]
        pub_sha = row["source_publication_sha256"]
        valid_episode_id = type(episode_id) is str and _EPISODE_ID_RE.fullmatch(episode_id) is not None
        valid_pub_sha = type(pub_sha) is str and _SHA.fullmatch(pub_sha) is not None
        valid_direction = direction in ("LONG", "SHORT")

        extra_failures: list[str] = []
        if not valid_episode_id:
            extra_failures.append("MISSING_EPISODE_ID")
        if not valid_pub_sha:
            extra_failures.append("INVALID_SOURCE_PROVENANCE")
        if extra_failures and row["admitted"]:
            row["admitted"] = False
            row["soft_score_val"] = None
            row["admission_reasons"] = tuple(dict.fromkeys(extra_failures))
        elif extra_failures:
            row["admission_reasons"] = tuple(dict.fromkeys((*row["admission_reasons"], *extra_failures)))

        opp_id = None
        dedupe_key = None
        if valid_direction and valid_episode_id and valid_pub_sha:
            opp_id = candidate_opportunity_v2_id(
                strategy_id=item.strategy_id,
                horizon_lane=item.horizon_lane,
                symbol=row["symbol"],
                direction=direction,
                episode_id=episode_id,
                source_publication_sha256=pub_sha,
            )
            dedupe_key = candidate_episode_dedupe_key(
                strategy_id=item.strategy_id,
                horizon_lane=item.horizon_lane,
                symbol=row["symbol"],
                direction=direction,
                episode_id=episode_id,
            )

        refs = list(row["evidence_refs"])
        if valid_episode_id and f"episode:{episode_id}" not in refs:
            refs.append(f"episode:{episode_id}")
        refs.append(f"strategy:{item.strategy_id}")
        refs.append(f"horizon:{item.horizon_lane}")

        row.update({
            "opportunity_id": opp_id,
            "episode_dedupe_key": dedupe_key,
            "episode_group_key": (
                (item.strategy_id, item.horizon_lane, row["symbol"], episode_id)
                if valid_episode_id else None
            ),
            "strategy_id": item.strategy_id,
            "horizon_lane": item.horizon_lane,
            "evidence_refs": tuple(dict.fromkeys(refs)),
        })
        evaluated.append(row)

    # Group records sharing an episode identity so the latest lifecycle disposition
    # strictly controls; non-episode records (ordinary NO_SETUP, SOURCE_BLOCKED,
    # insufficient warmup) pass straight through as independent rejected dispositions.
    by_episode: dict[tuple[str, str, str, str], list[dict]] = {}
    standalone_rows: list[dict] = []
    for row in evaluated:
        gkey = row["episode_group_key"]
        if gkey is None:
            standalone_rows.append(row)
        else:
            by_episode.setdefault(gkey, []).append(row)

    survivors: list[dict] = list(standalone_rows)
    deduped_ids: list[str] = []
    deduped_count = 0
    for group in by_episode.values():
        winner, dropped_rows = _resolve_episode_group(group)
        survivors.append(winner)
        deduped_count += len(dropped_rows)
        for dropped in dropped_rows:
            if dropped["opportunity_id"] is not None:
                deduped_ids.append(dropped["opportunity_id"])

    admitted_rows = [
        row for row in survivors
        if row["admitted"] and row["opportunity_id"] is not None
    ]
    admitted_rows.sort(
        key=lambda row: (
            -row["soft_score_val"],
            0 if row["market_status"] == "EXECUTABLE" else 1,
            row["symbol"],
            HORIZON_LANES.index(row["horizon_lane"]),
            row["strategy_id"],
            row["opportunity_id"],
        )
    )
    rank_by_opp = {row["opportunity_id"]: idx for idx, row in enumerate(admitted_rows, start=1)}

    # Detect same-symbol opposing-direction conflicts across admitted opportunities.
    tags_by_opp: dict[str, set[str]] = {row["opportunity_id"]: set() for row in admitted_rows}
    links_by_opp: dict[str, set[str]] = {row["opportunity_id"]: set() for row in admitted_rows}
    conflict_pairs_set: set[tuple[str, str]] = set()

    by_symbol: dict[str, list[dict]] = {}
    for row in admitted_rows:
        by_symbol.setdefault(row["symbol"], []).append(row)

    for symbol_rows in by_symbol.values():
        for i in range(len(symbol_rows)):
            left = symbol_rows[i]
            for j in range(i + 1, len(symbol_rows)):
                right = symbol_rows[j]
                if left["direction"] == right["direction"]:
                    continue
                tag = (
                    OPPOSING_HORIZON_CONFLICT
                    if left["horizon_lane"] != right["horizon_lane"]
                    else OPPOSING_DIRECTION_CONFLICT
                )
                l_id, r_id = left["opportunity_id"], right["opportunity_id"]
                tags_by_opp[l_id].add(tag)
                tags_by_opp[r_id].add(tag)
                links_by_opp[l_id].add(r_id)
                links_by_opp[r_id].add(l_id)
                conflict_pairs_set.add((l_id, r_id) if l_id < r_id else (r_id, l_id))

    opportunities: list[CandidateOpportunityV2] = []
    for row in admitted_rows:
        opp_id = row["opportunity_id"]
        ordered_tags = tuple(tag for tag in CONFLICT_TAGS if tag in tags_by_opp[opp_id])
        ordered_links = tuple(sorted(links_by_opp[opp_id]))
        opportunities.append(
            CandidateOpportunityV2(
                opportunity_id=opp_id,
                episode_dedupe_key=row["episode_dedupe_key"],
                strategy_id=row["strategy_id"],
                horizon_lane=row["horizon_lane"],
                symbol=row["symbol"],
                direction=row["direction"],
                episode_id=row["episode_id"],
                source_publication_sha256=row["source_publication_sha256"],
                source_card_id=row["source_card_id"],
                tick_utc=row["tick_utc"],
                market_status=row["market_status"],
                admitted=True,
                admission_reasons=row["admission_reasons"],
                soft_score=_text(row["soft_score_val"]),
                rank=rank_by_opp[opp_id],
                rr_net_of_cost=_text(row["rr_net_val"]),
                conflict_tags=ordered_tags,
                conflicting_opportunity_ids=ordered_links,
                evidence_refs=row["evidence_refs"],
                sample_id=row["sample_id"],
            )
        )

    rejected_rows = [row for row in survivors if not (row["admitted"] and row["opportunity_id"] is not None)]
    rejected_rows.sort(
        key=lambda row: (
            row["symbol"],
            HORIZON_LANES.index(row["horizon_lane"]),
            row["strategy_id"],
            row["source_card_id"],
        )
    )

    dispositions: list[OpportunityDispositionV2] = []
    for row in (*admitted_rows, *rejected_rows):
        is_admitted = bool(row["admitted"] and row["opportunity_id"] is not None)
        disp_id = digest([
            OPPORTUNITY_DISPOSITION_V2_SCHEMA,
            row["strategy_id"],
            row["horizon_lane"],
            row["symbol"],
            row["source_card_id"],
            row["tick_utc"],
            row["market_status"],
            is_admitted,
            list(row["admission_reasons"]),
        ])
        dispositions.append(
            OpportunityDispositionV2(
                disposition_id=disp_id,
                strategy_id=row["strategy_id"],
                horizon_lane=row["horizon_lane"],
                symbol=row["symbol"],
                source_card_id=row["source_card_id"],
                tick_utc=row["tick_utc"],
                market_status=row["market_status"],
                disposition_status="ADMITTED" if is_admitted else "REJECTED",
                admitted=is_admitted,
                reasons=row["admission_reasons"],
                evaluated_ms=row["evaluated_ms"],
                opportunity_id=row["opportunity_id"] if is_admitted else None,
                direction=row["direction"],
                episode_id=row["episode_id"] if type(row["episode_id"]) is str else None,
                source_publication_sha256=(
                    row["source_publication_sha256"]
                    if type(row["source_publication_sha256"]) is str and _SHA.fullmatch(row["source_publication_sha256"])
                    else None
                ),
                evidence_refs=row["evidence_refs"],
                sample_id=row["sample_id"],
            )
        )

    return CrossHorizonSelectionV2(
        tick_utc=tick_utc,
        opportunities=tuple(opportunities),
        deduplicated_count=deduped_count,
        deduplicated_opportunity_ids=tuple(sorted(deduped_ids)),
        conflict_pairs=tuple(sorted(conflict_pairs_set)),
        dispositions=tuple(dispositions),
    )
