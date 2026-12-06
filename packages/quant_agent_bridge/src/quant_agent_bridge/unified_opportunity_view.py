"""Typed, fail-closed aggregation for unified V4 opportunity cards.

Aggregates deterministic Core Card A facts, verified Radar V2 market context,
authoritative qualification metadata, deterministic position sizing, and optional
verified EventAdvisoryV2 commentary without allowing AI output to mutate
geometry, qualification, risk, or lifecycle state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
import math
import re
from typing import Literal

from quant_core.monitoring_contracts import (
    ACCOUNT_STATUSES,
    CandidateEventV1,
    utc_milliseconds,
)
from quant_core.opportunity_triage import OpportunityAssessmentV1
from quant_core.portfolio_risk import (
    RISK_PROFILE_BOUNDS,
    OwnerRiskPolicy,
    PositionSizingV1,
)

from .advisory_policy import (
    ADVISORY_ELIGIBILITY_LABELS,
    ECONOMIC_STATUS_BADGE_LABELS,
    AdvisoryEligibilityPolicyV1,
    AdvisoryMetadataV1,
    require_advisory_metadata_binding,
)
from .candidate_events import require_event_card_binding
from .context_reader import SYMBOLS, ContextValidationError, extract_verified_atr, validate_query_response
from .event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    EventAdvisoryV2,
    validate_event_advisory_v2,
)
from .facade import BridgeError, card_evidence, positive_timestamp, source_as_of
from .review_privacy import redact_untrusted_text

UNIFIED_VIEW_SCHEMA = "QUANT_UNIFIED_OPPORTUNITY_VIEW_V1"
RENDER_MODE_UNIFIED_PREMIUM_V4 = "UNIFIED_PREMIUM_V4"
RENDER_MODE_DUAL_CARD = "DUAL_CARD"
RENDER_MODES: tuple[str, ...] = (RENDER_MODE_UNIFIED_PREMIUM_V4, RENDER_MODE_DUAL_CARD)
DEFAULT_CANDIDATE_RENDER_MODE = RENDER_MODE_UNIFIED_PREMIUM_V4
DEFAULT_MAX_ADVISORY_AGE_MS = 300_000
DELIVERY_LABEL_AI_DISABLED = "AI_DISABLED"
DELIVERY_LABEL_AI_UNAVAILABLE = "AI_UNAVAILABLE"
DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY = "DETERMINISTIC_CORE_ONLY"

TERMINAL_MARKET_STATUSES = frozenset({"INVALID", "EXPIRED", "SUPERSEDED"})
KNOWN_CARD_STATUSES = frozenset(
    {"EXECUTABLE", "WATCH", "INVALID", "NO_SETUP", "NOT_EVALUATED", "SOURCE_BLOCKED"}
)

HORIZON_LABELS: dict[str, str] = {
    "INTRADAY": "日内 4–12h",
    "SWING_SHORT": "短波段 24–48h",
    "SWING_MEDIUM": "中波段 72–120h",
}

RISK_PROFILE_LABELS: dict[str, str] = {
    "RESEARCH_SHADOW": "影子档位 (0%)",
    "CONSERVATIVE_PILOT": "保守试点档位",
    "STANDARD": "标准档位",
    "OWNER_CEILING": "Owner 上限档位",
}

_DECIMAL_RE = re.compile(r"\A[+-]?\d+(?:\.\d+)?\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _parse_decimal(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if type(value) is str and _DECIMAL_RE.fullmatch(value) and len(value) <= 96:
        try:
            dec = Decimal(value)
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _exact_decimal_str(value: object) -> str | None:
    """Return exact decimal text preserving tick precision, or None if invalid."""
    if value is None or type(value) is bool:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return format(value, "f")
    if type(value) is int:
        return str(value)
    if type(value) is str and _DECIMAL_RE.fullmatch(value) and len(value) <= 96:
        if _parse_decimal(value) is None:
            return None
        return value
    return None


OBSERVED_QUOTE_SOURCE = "QUOTE_OBSERVED_ONLY"
EXCHANGE_OI_PROVENANCE = "EXCHANGE_REPORTED_POINT_IN_TIME"


def _observed_quote_spread(quote_values: Mapping) -> str | None:
    spread = _parse_decimal(quote_values.get("spread"))
    if spread is not None and spread >= 0:
        return _exact_decimal_str(quote_values.get("spread"))
    bid = _parse_decimal(quote_values.get("bidPrice"))
    ask = _parse_decimal(quote_values.get("askPrice"))
    if bid is not None and ask is not None and 0 < bid <= ask:
        # Two bounded decimal strings can span both sides of the decimal point.
        with localcontext(Context(prec=192)):
            return format(ask - bid, "f")
    return None


def _observed_open_interest(card_context: Mapping) -> str | None:
    oi = card_context.get("oi")
    values = oi.get("values") if isinstance(oi, Mapping) else None
    if isinstance(values, Mapping):
        raw = values.get("openInterest")
        oi_base = _parse_decimal(raw)
        if oi_base is not None and oi_base >= 0:
            return _exact_decimal_str(raw)
    return None


def format_tick_decimal(raw: str | Decimal | None, *, grouping: bool = True) -> str:
    """Format a decimal price/number preserving every fractional tick digit verbatim."""
    text = _exact_decimal_str(raw)
    if text is None:
        return "未提供"
    sign = ""
    if text[0] in ("+", "-"):
        sign, text = text[0], text[1:]
    if "." in text:
        int_part, frac_part = text.split(".", 1)
    else:
        int_part, frac_part = text, None
    int_clean = int_part.lstrip("0") or "0"
    if grouping and len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean
    if frac_part is not None:
        return f"{sign}{int_formatted}.{frac_part}"
    return f"{sign}{int_formatted}"


def format_analytical_decimal(
    raw: str | Decimal | int | None,
    *,
    signed: bool = False,
    grouping: bool = True,
    unavailable: str = "暂不可用",
) -> str:
    """Display-only formatter for derived analytical metrics (ATR, OI, spread, R ratios).

    Preserves exact internal Decimal payloads on view models while formatting
    derived values cleanly for mobile viewports (2-decimal for >=1, up to 4
    significant decimals for 0.01..1, up to 6 decimals for <0.01). Never emits
    30+ fractional digits.
    """
    dec = _parse_decimal(raw)
    if dec is None:
        return unavailable
    if dec == 0:
        return "0"
    abs_val = dec.copy_abs()
    if abs_val >= Decimal("1"):
        quant, min_frac = Decimal("0.01"), 2
    elif abs_val >= Decimal("0.01"):
        quant, min_frac = Decimal("0.0001"), 2
    else:
        quant, min_frac = Decimal("0.000001"), 4

    try:
        with localcontext(Context(prec=80, rounding=ROUND_HALF_EVEN)):
            q = abs_val.quantize(quant, rounding=ROUND_HALF_EVEN)
    except InvalidOperation:
        return unavailable
    if q == 0:
        if signed:
            return "+<0.000001" if dec > 0 else "−<0.000001"
        return "<0.000001" if dec > 0 else "-<0.000001"

    text = format(q, "f")
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        while len(frac_part) > min_frac and frac_part.endswith("0"):
            frac_part = frac_part[:-1]
    else:
        int_part, frac_part = text, "0" * min_frac

    int_clean = int_part.lstrip("0") or "0"
    if grouping and len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean

    if dec < 0:
        sign = "−" if signed else "-"
    elif signed and dec > 0:
        sign = "+"
    else:
        sign = ""
    return f"{sign}{int_formatted}.{frac_part}" if frac_part else f"{sign}{int_formatted}"


def _trim_decimal_str(value: Decimal) -> str:
    """Format finite Decimal trimming only fractional trailing zeros (never integer zeros)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _format_pct_trim(fraction: Decimal) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        pct = fraction * Decimal(100)
        q = pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        text = format(q, "f")
        if text.endswith(".00"):
            return text[:-3] + "%"
        if q.copy_abs() < Decimal("1"):
            return text + "%"
        return _trim_decimal_str(q) + "%"


def _format_signed_pct(ratio: Decimal) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        pct = ratio * Decimal(100)
        abs_pct = pct.copy_abs()
        quant = Decimal("0.01") if abs_pct >= Decimal("0.01") or abs_pct == 0 else Decimal("0.0001")
        q = pct.quantize(quant, rounding=ROUND_HALF_EVEN)
        sign = "+" if q > 0 else ("−" if q < 0 else "")
        body = _trim_decimal_str(q.copy_abs()) if quant == Decimal("0.0001") else format(q.copy_abs(), "f")
        return f"{sign}{body}%"


def _format_r(value: Decimal, *, signed: bool = True) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        q = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if signed:
            sign = "+" if q > 0 else ("−" if q < 0 else "")
            return f"{sign}{format(q.copy_abs(), 'f')}R"
        return f"{format(q, 'f')}R"


def _split_symbol(symbol: str) -> tuple[str, str]:
    if symbol.endswith("USDT") and len(symbol) > 4:
        return symbol[:-4], "USDT"
    return symbol, "USDT"


def _extract_exit_fractions(
    targets_raw: Sequence[Mapping],
    explicit_fractions: Mapping[str, Decimal | str] | Sequence[tuple[str, Decimal | str]] | None,
) -> dict[str, Decimal]:
    parsed: dict[str, Decimal] = {}
    if explicit_fractions is not None:
        items = explicit_fractions.items() if isinstance(explicit_fractions, Mapping) else explicit_fractions
        for label, raw_frac in items:
            frac = _parse_decimal(raw_frac)
            if type(label) is not str or frac is None or not (Decimal(0) < frac <= Decimal(1)):
                raise BridgeError("INVALID_EXIT_FRACTION")
            parsed[label] = frac
    else:
        for row in targets_raw:
            if not isinstance(row, Mapping):
                continue
            label = row.get("label")
            raw_frac = row.get("exit_fraction", row.get("weight"))
            if raw_frac is None:
                continue
            frac = _parse_decimal(raw_frac)
            if type(label) is not str or frac is None or not (Decimal(0) < frac <= Decimal(1)):
                raise BridgeError("INVALID_EXIT_FRACTION")
            parsed[label] = frac
    if parsed:
        total = sum(parsed.values(), Decimal(0))
        if total > Decimal(1):
            raise BridgeError("INVALID_EXIT_FRACTION_SUM")
    return parsed


def _proportional_weights(segments: Sequence[tuple[str, Decimal]]) -> tuple[tuple[str, Decimal, int], ...]:
    if not segments:
        return ()
    max_scale = 0
    for _, frac in segments:
        exp = frac.as_tuple().exponent
        if type(exp) is int and exp < 0:
            max_scale = max(max_scale, -exp)
    scale = Decimal(10) ** max_scale
    ints = [int((frac * scale).to_integral_value(rounding=ROUND_HALF_EVEN)) for _, frac in segments]
    if any(val <= 0 for val in ints):
        raise BridgeError("INVALID_EXIT_FRACTION")
    divisor = math.gcd(*ints)
    if divisor <= 0:
        divisor = 1
    return tuple((label, frac, val // divisor) for (label, frac), val in zip(segments, ints, strict=True))


@dataclass(frozen=True, slots=True)
class TargetLevelView:
    label: str
    price: str | None
    net_r: str | None
    gross_r: str | None
    exit_fraction: Decimal | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class WeightedExitScenarioView:
    label: str
    gross_r: Decimal


@dataclass(frozen=True, slots=True)
class ExitAllocationView:
    available: bool
    segments: tuple[tuple[str, Decimal, int], ...]
    runner_fraction: Decimal | None
    runner_note: str | None
    scenarios: tuple[WeightedExitScenarioView, ...]


@dataclass(frozen=True, slots=True)
class RiskSummaryView:
    risk_profile: str | None
    risk_profile_label: str
    configured_risk_range: str
    configured_portfolio_range: str
    leverage_cap: str
    sizing_status: str
    sizing_reason_code: str | None
    quantity: str | None
    base_asset: str
    notional_usdt: str | None
    actual_risk_usdt: str | None
    effective_risk_budget_usdt: str | None
    post_trade_leverage: str | None
    binding_constraint: str | None
    account_context_status: str
    fee_bps: str | None
    slippage_bps: str | None


@dataclass(frozen=True, slots=True)
class MarketStateView:
    structure_label: str
    structure_color: str
    volatility_label: str
    orderbook_label: str
    atr_4h: str | None
    stop_to_atr_ratio: str | None
    funding_rate: str | None
    funding_provenance: str
    key_level_distance: str | None
    quote_provenance: str
    volatility_source: str = "UNAVAILABLE"
    liquidity_source: str = "UNAVAILABLE"
    atr_1h: str | None = None
    atr_unit: str | None = None
    atr_source: str = "UNAVAILABLE"
    atr_event_ms: int | None = None
    atr_available_ms: int | None = None
    atr_source_sha: str | None = None
    atr_lane: str | None = None
    obstacle_levels: tuple[tuple[str, str], ...] = ()
    first_obstacle_price: str | None = None
    oi_base: str | None = None
    oi_delta_base: str | None = None
    spread_usdt: str | None = None
    mark_price: str | None = None
    price_source: str = "UNAVAILABLE"
    context_status: str = "UNAVAILABLE"
    missing_features: tuple[str, ...] = ()
    oi_provenance: str = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class AdvisoryPanelView:
    state: Literal["VERIFIED", "FALLBACK", "ABSENT"]
    delivery_label: str
    routing_tier: str | None
    advisory_id: str | None
    model_requested: str | None
    model_executed: str | None
    generated_utc: str | None
    summary_line: str
    grounded_thesis: str | None
    contradictory_evidence: tuple[str, ...]
    uncertainty_notes: tuple[str, ...]
    failure_scenarios: tuple[str, ...]
    conditional_playbook: str | None
    referenced_numbers: tuple[tuple[str, str], ...]
    rejection_note: str | None = None


@dataclass(frozen=True, slots=True)
class UnifiedOpportunityViewV1:
    """Typed, immutable view model for rendering JSON 2.0 unified Feishu cards."""

    symbol: str
    base_asset: str
    quote_asset: str
    card_id: str
    episode_id: str | None
    candidate_id: str | None
    source_publication_sha256: str | None
    revision: int | None
    evidence_lane: Literal["GENUINE", "SYNTHETIC"]
    raw_evidence: str
    is_historical_demo: bool
    is_expired: bool
    is_terminal: bool
    allow_state_writing_actions: bool
    market_status: str
    direction: str | None
    strategy_id: str
    strategy_version: str | None
    horizon_lane: str | None
    policy_version: str | None
    advisory_eligibility: str | None
    economic_status: str | None
    conflict_tags: tuple[str, ...]
    conflicting_opportunity_ids: tuple[str, ...]
    critical_notices: tuple[str, ...]
    reasons: tuple[str, ...]
    evaluated_ms: int | None
    source_as_of_ms: int | None
    expires_at_ms: int | None
    entry_reference: str | None
    entry_low: str | None
    entry_high: str | None
    is_entry_band: bool
    hard_stop: str | None
    invalidation_price: str | None
    stop_distance_pct: str | None
    unit_stop_loss_usdt: str | None
    net_planned_r: str | None
    targets: tuple[TargetLevelView, ...]
    exit_allocation: ExitAllocationView
    market_state: MarketStateView
    risk: RiskSummaryView
    advisory: AdvisoryPanelView
    entry_kind: str = "UNAVAILABLE"
    stop_semantics: str = "UNAVAILABLE"
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_UNIFIED_OPPORTUNITY_VIEW_V1"] = UNIFIED_VIEW_SCHEMA
    source_schema: str | None = None
    blocker_actual_r: str | None = None
    blocker_required_r: str | None = None
    confirmation_line: str | None = None
    invalidation_observed_price: str | None = None


def _extract_market_state(
    card: Mapping,
    validated_context: Mapping | None,
    *,
    entry_dec: Decimal | None,
    stop_dec: Decimal | None,
    atr_4h_override: Decimal | str | None,
    router_state: Mapping | None = None,
) -> MarketStateView:
    features_view = card.get("features_view") if isinstance(card.get("features_view"), Mapping) else {}
    four_raw = (
        card.get("current_regime_4h")
        if isinstance(card.get("current_regime_4h"), Mapping)
        else features_view.get("regime_4h")
    )
    four = four_raw if isinstance(four_raw, Mapping) else {}
    ctx = validated_context.get("context") if isinstance(validated_context, Mapping) else None
    ctx_features = ctx.get("features") if isinstance(ctx, Mapping) and isinstance(ctx.get("features"), Mapping) else {}
    router = router_state if isinstance(router_state, Mapping) else {}

    # 1. Market structure label & semantic color
    structure_label = "未提供"
    structure_color = "grey-950"
    regime_blk = ctx_features.get("regime") if isinstance(ctx_features.get("regime"), Mapping) else None
    if regime_blk and regime_blk.get("status") == "OK":
        raw_reg = (regime_blk.get("values") or {}).get("regime_1d_4h", "")
        if "|" in raw_reg:
            d1_raw, h4_raw = raw_reg.split("|", 1)
            d1 = d1_raw.removeprefix("1D_")
            h4 = h4_raw.removeprefix("4H_")
            if d1 == "UP" and h4 == "UP":
                structure_label, structure_color = "多头趋势", "turquoise"
            elif d1 == "DOWN" and h4 == "DOWN":
                structure_label, structure_color = "空头趋势", "red"
            else:
                reg_map = {"UP": "上行", "DOWN": "下行", "RANGE": "震荡", "TRANSITION": "过渡"}
                structure_label = f"1D{reg_map.get(d1, d1)} / 4H{reg_map.get(h4, h4)}"
                structure_color = "orange" if d1 != h4 else "grey-950"
    elif four.get("state") in ("UP", "DOWN", "RANGE", "TRANSITION"):
        state = four["state"]
        if state == "UP":
            structure_label, structure_color = "4H 多头", "turquoise"
        elif state == "DOWN":
            structure_label, structure_color = "4H 空头", "red"
        else:
            structure_label = {"RANGE": "4H 震荡", "TRANSITION": "4H 过渡"}[state]

    # 2. Volatility label: prefer verified Router V2 price volatility; otherwise label
    #    compression.z accurately as taker-flow variance proxy (never plain price volatility).
    volatility_label = "未提供"
    volatility_source = "UNAVAILABLE"
    router_vol = router.get("volatility")
    if router_vol in ("LOW", "NORMAL", "HIGH"):
        volatility_label = {"LOW": "低波动 (Router V2)", "NORMAL": "正常波动 (Router V2)", "HIGH": "高波动 (Router V2)"}[router_vol]
        volatility_source = "ROUTER_V2"
    else:
        comp_blk = ctx_features.get("compression") if isinstance(ctx_features.get("compression"), Mapping) else None
        if comp_blk and comp_blk.get("status") == "OK":
            z_dec = _parse_decimal((comp_blk.get("values") or {}).get("z"))
            if z_dec is not None:
                volatility_source = "TAKER_FLOW_VARIANCE_PROXY"
                if z_dec >= Decimal("1.0"):
                    volatility_label = "流方差压缩(代理)"
                elif z_dec <= Decimal("-1.0"):
                    volatility_label = "流方差扩张(代理)"
                else:
                    volatility_label = "流方差正常(代理)"

    # 3. Orderbook / liquidity label: never confuse quote observed with proven liquidity normal.
    reasons = [r for r in (card.get("reasons") or ()) if isinstance(r, str)]
    card_ctx = card.get("card_context") if isinstance(card.get("card_context"), Mapping) else {}
    quote_obs = card_ctx.get("quote") if isinstance(card_ctx.get("quote"), Mapping) else {}
    depth_obs = card_ctx.get("depth") if isinstance(card_ctx.get("depth"), Mapping) else {}
    mark_obs = card_ctx.get("mark") if isinstance(card_ctx.get("mark"), Mapping) else {}
    quote_vals = quote_obs.get("values") if isinstance(quote_obs.get("values"), Mapping) else {}
    mark_vals = mark_obs.get("values") if isinstance(mark_obs.get("values"), Mapping) else {}
    no_setup_snapshot = card.get("market_status") == "NO_SETUP" and card.get("plan") is None
    observed_spread = _observed_quote_spread(quote_vals) if no_setup_snapshot else None
    router_liq = router.get("liquidity")
    liquidity_source = "UNAVAILABLE"

    if "REFERENCE_DEPTH_INSUFFICIENT" in reasons:
        orderbook_label = "深度不足"
        liquidity_source = "CORE_REASON"
    elif "QUOTE_DEPTH_INCONSISTENT" in reasons:
        orderbook_label = "盘口异常"
        liquidity_source = "CORE_REASON"
    elif "MARK_INDEX_BASIS_LIMIT" in reasons:
        orderbook_label = "基差超限"
        liquidity_source = "CORE_REASON"
    elif router_liq in ("NORMAL", "STRESS"):
        orderbook_label = "流动性正常 (Router V2)" if router_liq == "NORMAL" else "流动性承压 (STRESS)"
        liquidity_source = "ROUTER_V2"
    elif observed_spread is not None or (
        quote_vals.get("bidPrice") is not None and quote_vals.get("askPrice") is not None
    ):
        orderbook_label = "盘口已采(流动性未证)" if depth_obs else "报价已采(流动性未证)"
        liquidity_source = OBSERVED_QUOTE_SOURCE
    else:
        orderbook_label = "未复核"

    # 4. Authoritative causal ATR (prefer verified QUANT_CAUSAL_ATR_EXT_V1 extension or typed override)
    ext_atr_4h = extract_verified_atr(validated_context, frame="4h")
    ext_atr_1h = extract_verified_atr(validated_context, frame="1h")
    atr_1h_str = ext_atr_1h["value"] if ext_atr_1h is not None else None
    atr_unit: str | None = None
    atr_source = "UNAVAILABLE"
    atr_event_ms: int | None = None
    atr_available_ms: int | None = None
    atr_source_sha: str | None = None
    atr_lane: str | None = None

    atr_raw = atr_4h_override
    if atr_raw is not None:
        atr_source = "EXPLICIT_VERIFIED_INPUT"
        atr_unit = "QUOTE_PRICE_USDT"
    elif ext_atr_4h is not None:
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
    if atr_raw is None and isinstance(features_view.get("atr_4h"), (str, Decimal, int)):
        atr_raw = features_view.get("atr_4h")
        atr_source = "CARD_FEATURES_VIEW"
        atr_unit = "QUOTE_PRICE_USDT"
    plan = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
    if atr_raw is None and isinstance(plan.get("atr_4h"), (str, Decimal, int)):
        atr_raw = plan.get("atr_4h")
        atr_source = "CARD_PLAN"
        atr_unit = "QUOTE_PRICE_USDT"
    atr_dec = _parse_decimal(atr_raw)
    if atr_dec is not None and atr_dec > 0:
        atr_4h_str = _exact_decimal_str(atr_raw)
    else:
        atr_4h_str = None
        atr_source = "UNAVAILABLE"
        atr_unit = ext_atr_1h["unit"] if ext_atr_1h is not None else None
        atr_event_ms = ext_atr_1h["event_ms"] if ext_atr_1h is not None else None
        atr_available_ms = ext_atr_1h["available_ms"] if ext_atr_1h is not None else None
        atr_source_sha = ext_atr_1h["source_sha"] if ext_atr_1h is not None else None
        atr_lane = f"{ext_atr_1h['namespace']}/{ext_atr_1h['basis']}" if ext_atr_1h is not None else None

    stop_to_atr_ratio = None
    if atr_dec is not None and atr_dec > 0 and entry_dec is not None and stop_dec is not None:
        stop_dist = (entry_dec - stop_dec).copy_abs()
        if stop_dist > 0:
            with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
                ratio = (stop_dist / atr_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
                stop_to_atr_ratio = f"{format(ratio, 'f')}x ATR"

    # 5. Funding rate & provenance
    funding_rate = None
    funding_provenance = "UNAVAILABLE"
    funding_blk = ctx_features.get("funding") if isinstance(ctx_features.get("funding"), Mapping) else None
    if funding_blk and funding_blk.get("status") == "OK":
        rate_dec = _parse_decimal((funding_blk.get("values") or {}).get("rate"))
        if rate_dec is not None:
            funding_rate = _format_signed_pct(rate_dec)
            funding_provenance = "RADAR_V2_SETTLED"
    if funding_rate is None and mark_vals.get("lastFundingRate") is not None:
        rate_dec = _parse_decimal(mark_vals.get("lastFundingRate"))
        if rate_dec is not None:
            funding_rate = _format_signed_pct(rate_dec)
            funding_provenance = "CARD_MARK_SNAPSHOT"

    # 6. Key level / obstacle distance
    key_level_distance = None
    obstacles = plan.get("obstacles") if isinstance(plan.get("obstacles"), Mapping) else {}
    first_obs = obstacles.get("first") if isinstance(obstacles.get("first"), Mapping) else {}
    first_price = _exact_decimal_str(first_obs.get("price"))
    first_r = _exact_decimal_str(plan.get("first_obstacle_after_cost_r"))
    if first_price is not None:
        frame = str(first_obs.get("frame") or "").strip()
        frame_note = f"({frame})" if frame else ""
        r_note = (
            f" · 净空间 {format_analytical_decimal(first_r, grouping=False)}R"
            if first_r is not None else ""
        )
        key_level_distance = f"{format_tick_decimal(first_price)}{frame_note}{r_note}"

    levels = []
    for frame in ("4h", "1d"):
        level = obstacles.get(frame)
        price = _exact_decimal_str(level.get("price")) if isinstance(level, Mapping) else None
        if price is not None:
            levels.append((frame.upper(), price))

    oi = ctx_features.get("oi")
    oi_values = oi.get("values") if isinstance(oi, Mapping) and oi.get("status") == "OK" else None
    lag5 = oi_values.get("lag5") if isinstance(oi_values, Mapping) else None
    oi_delta = (
        _exact_decimal_str(lag5.get("delta_base"))
        if isinstance(lag5, Mapping) and lag5.get("status") == "OK" else None
    )

    # 7. Observed market price, context completeness & quote provenance note
    obs_price = None
    price_source = "UNAVAILABLE"
    mark_p = _exact_decimal_str(mark_vals.get("markPrice"))
    mark_p_dec = _parse_decimal(mark_p)
    if mark_p is not None and mark_p_dec is not None and mark_p_dec > 0:
        obs_price, price_source = mark_p, "MARK_PRICE"
    else:
        bid_p = _exact_decimal_str(quote_vals.get("bidPrice"))
        ask_p = _exact_decimal_str(quote_vals.get("askPrice"))
        bid_d, ask_d = _parse_decimal(bid_p), _parse_decimal(ask_p)
        if bid_d is not None and ask_d is not None and bid_d > 0 and ask_d > 0:
            with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
                obs_price, price_source = format((bid_d + ask_d) / Decimal(2), "f"), "QUOTE_MID"
        elif bid_d is not None and bid_d > 0:
            obs_price, price_source = bid_p, "QUOTE_BID"

    context_status = "CONTEXT_ABSENT"
    missing_features: tuple[str, ...] = ()
    if isinstance(ctx, Mapping):
        context_status = str(ctx.get("context_status") or "UNKNOWN")
        missing_features = tuple(
            sorted(
                k.upper()
                for k, v in ctx_features.items()
                if isinstance(v, Mapping) and v.get("status") != "OK"
            )
        )
    elif isinstance(validated_context, Mapping) and validated_context.get("reason"):
        context_status = str(validated_context["reason"])

    receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
    origin = receipt.get("source_origin") or "UNAVAILABLE"
    q_age = quote_obs.get("age_ms")
    age_frag = f"报价延迟 {q_age}ms" if type(q_age) is int and q_age >= 0 else "报价延迟未知"
    if ctx is not None:
        quote_provenance = f"{origin} · Radar {ctx.get('context_status', 'UNKNOWN')} · {age_frag}"
    else:
        quote_provenance = f"{origin} · {age_frag}"

    oi_base = (_observed_open_interest(card_ctx) if no_setup_snapshot
               else _exact_decimal_str(plan.get("open_interest_base")))
    oi_provenance = "UNAVAILABLE"
    if oi_base is not None:
        oi_provenance = EXCHANGE_OI_PROVENANCE if no_setup_snapshot else "PLAN_SNAPSHOT"

    return MarketStateView(
        structure_label=structure_label,
        structure_color=structure_color,
        volatility_label=volatility_label,
        orderbook_label=orderbook_label,
        atr_4h=atr_4h_str,
        stop_to_atr_ratio=stop_to_atr_ratio,
        funding_rate=funding_rate,
        funding_provenance=funding_provenance,
        key_level_distance=key_level_distance,
        quote_provenance=quote_provenance,
        volatility_source=volatility_source,
        liquidity_source=liquidity_source,
        atr_1h=atr_1h_str,
        atr_unit=atr_unit,
        atr_source=atr_source,
        atr_event_ms=atr_event_ms,
        atr_available_ms=atr_available_ms,
        atr_source_sha=atr_source_sha,
        atr_lane=atr_lane,
        obstacle_levels=tuple(levels),
        first_obstacle_price=first_price,
        oi_base=oi_base,
        oi_delta_base=oi_delta,
        spread_usdt=observed_spread if no_setup_snapshot else _exact_decimal_str(plan.get("spread_usdt")),
        mark_price=obs_price,
        price_source=price_source,
        context_status=context_status,
        missing_features=missing_features,
        oi_provenance=oi_provenance,
    )


def _extract_risk_summary(
    card: Mapping,
    base_asset: str,
    *,
    advisory_metadata: AdvisoryMetadataV1 | None,
    sizing: PositionSizingV1 | None,
    risk_policy: OwnerRiskPolicy | None,
    instrument_leverage: Decimal | str | None,
) -> RiskSummaryView:
    profile = None
    if advisory_metadata is not None:
        profile = advisory_metadata.risk_profile
    elif sizing is not None and sizing.risk_profile is not None:
        profile = sizing.risk_profile
    elif risk_policy is not None:
        profile = risk_policy.risk_profile

    if profile is not None and profile in RISK_PROFILE_BOUNDS:
        bounds = RISK_PROFILE_BOUNDS[profile]
        profile_label = RISK_PROFILE_LABELS.get(profile, profile)
        if bounds.min_per_trade == bounds.max_per_trade:
            configured_risk_range = _format_pct_trim(bounds.min_per_trade)
        else:
            configured_risk_range = (
                f"{_format_pct_trim(bounds.min_per_trade)}–{_format_pct_trim(bounds.max_per_trade)}"
            )
        if bounds.min_portfolio == bounds.max_portfolio:
            configured_portfolio_range = _format_pct_trim(bounds.min_portfolio)
        else:
            configured_portfolio_range = (
                f"{_format_pct_trim(bounds.min_portfolio)}–{_format_pct_trim(bounds.max_portfolio)}"
            )
        if risk_policy is not None and risk_policy.risk_profile == profile:
            configured_risk_range = f"{_format_pct_trim(risk_policy.per_trade_risk_pct)}（范围 {configured_risk_range}）"
    else:
        profile_label = "未配置风险档位"
        configured_risk_range = "未提供"
        configured_portfolio_range = "未提供"

    lev_cap_dec = _parse_decimal(instrument_leverage)
    if lev_cap_dec is None and risk_policy is not None:
        lev_cap_dec = risk_policy.max_leverage_cap
    if lev_cap_dec is not None and lev_cap_dec > 0:
        lev_text = _trim_decimal_str(lev_cap_dec)
        leverage_cap = f"{lev_text}x"
    else:
        leverage_cap = "未提供"

    acct_status = card.get("account_context_status")
    if type(acct_status) is not str or acct_status not in ACCOUNT_STATUSES:
        acct_status = "UNAVAILABLE"

    fee_bps = None
    slippage_bps = None
    if risk_policy is not None:
        fee_bps = format(risk_policy.fee_bps, "f")
        slippage_bps = format(risk_policy.slippage_bps, "f")
    else:
        plan = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
        if plan.get("fee_rate_each_side") is not None:
            fee_dec = _parse_decimal(plan.get("fee_rate_each_side"))
            if fee_dec is not None:
                fee_bps = format((fee_dec * Decimal(10_000)).normalize(), "f")

    if sizing is not None:
        return RiskSummaryView(
            risk_profile=profile,
            risk_profile_label=profile_label,
            configured_risk_range=configured_risk_range,
            configured_portfolio_range=configured_portfolio_range,
            leverage_cap=leverage_cap,
            sizing_status=sizing.status,
            sizing_reason_code=sizing.reason_code,
            quantity=sizing.quantity if sizing.status == "OK" else None,
            base_asset=base_asset,
            notional_usdt=sizing.notional_usdt if sizing.status == "OK" else None,
            actual_risk_usdt=sizing.actual_risk_usdt if sizing.status == "OK" else None,
            effective_risk_budget_usdt=sizing.effective_risk_budget_usdt,
            post_trade_leverage=sizing.post_trade_leverage if sizing.status == "OK" else None,
            binding_constraint=sizing.binding_constraint if sizing.status == "OK" else None,
            account_context_status=acct_status,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
        )

    meta_sizing_status = advisory_metadata.sizing_status if advisory_metadata is not None else None
    meta_sizing_reason = advisory_metadata.sizing_reason_code if advisory_metadata is not None else None
    return RiskSummaryView(
        risk_profile=profile,
        risk_profile_label=profile_label,
        configured_risk_range=configured_risk_range,
        configured_portfolio_range=configured_portfolio_range,
        leverage_cap=leverage_cap,
        sizing_status=meta_sizing_status or "UNAVAILABLE",
        sizing_reason_code=meta_sizing_reason,
        quantity=None,
        base_asset=base_asset,
        notional_usdt=None,
        actual_risk_usdt=None,
        effective_risk_budget_usdt=None,
        post_trade_leverage=None,
        binding_constraint=None,
        account_context_status=acct_status,
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
    )


def _bind_advisory_panel(
    card: Mapping,
    *,
    event: CandidateEventV1 | None,
    advisory: EventAdvisoryV2 | None,
    delivery_label: str | None,
    advisory_note: str | None,
    now_ms: int | None,
    max_advisory_age_ms: int,
    stale_advisory_policy: Literal["REJECT", "FALLBACK"],
) -> AdvisoryPanelView:
    cleaned_note = redact_untrusted_text(advisory_note) if isinstance(advisory_note, str) and advisory_note.strip() else None
    if advisory is None:
        if delivery_label == DELIVERY_LABEL_FALLBACK:
            return AdvisoryPanelView(
                state="FALLBACK",
                delivery_label=DELIVERY_LABEL_FALLBACK,
                routing_tier=None,
                advisory_id=None,
                model_requested=None,
                model_executed=None,
                generated_utc=None,
                summary_line="AI 研判暂不可用（已降级至确定性核心卡片，几何/资格/风控保持不变）。",
                grounded_thesis=None,
                contradictory_evidence=(),
                uncertainty_notes=(),
                failure_scenarios=(),
                conditional_playbook=None,
                referenced_numbers=(),
                rejection_note=cleaned_note,
            )
        if delivery_label == DELIVERY_LABEL_AI_UNAVAILABLE:
            return AdvisoryPanelView(
                state="FALLBACK",
                delivery_label=DELIVERY_LABEL_AI_UNAVAILABLE,
                routing_tier=None,
                advisory_id=None,
                model_requested=None,
                model_executed=None,
                generated_utc=None,
                summary_line="AI 研判暂不可用 · 仅展示确定性 Core 事实，不改变几何、资格或风控。",
                grounded_thesis=None,
                contradictory_evidence=(),
                uncertainty_notes=(),
                failure_scenarios=(),
                conditional_playbook=None,
                referenced_numbers=(),
                rejection_note=cleaned_note,
            )
        if delivery_label == DELIVERY_LABEL_AI_DISABLED:
            return AdvisoryPanelView(
                state="ABSENT",
                delivery_label=DELIVERY_LABEL_AI_DISABLED,
                routing_tier=None,
                advisory_id=None,
                model_requested=None,
                model_executed=None,
                generated_utc=None,
                summary_line="AI 研判未启用 · 仅展示确定性 Core 事实，不改变几何、资格或风控。",
                grounded_thesis=None,
                contradictory_evidence=(),
                uncertainty_notes=(),
                failure_scenarios=(),
                conditional_playbook=None,
                referenced_numbers=(),
                rejection_note=cleaned_note,
            )
        if delivery_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY:
            return AdvisoryPanelView(
                state="ABSENT",
                delivery_label=DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
                routing_tier=None,
                advisory_id=None,
                model_requested=None,
                model_executed=None,
                generated_utc=None,
                summary_line=(
                    "AI 研判按策略/冷却跳过 · 仅展示确定性 Core 事实，不改变几何、资格或风控。"
                    if cleaned_note
                    else "未附加 AI 研判 · 仅展示确定性 Core 事实，不改变状态或风控。"
                ),
                grounded_thesis=None,
                contradictory_evidence=(),
                uncertainty_notes=(),
                failure_scenarios=(),
                conditional_playbook=None,
                referenced_numbers=(),
                rejection_note=cleaned_note,
            )
        return AdvisoryPanelView(
            state="ABSENT",
            delivery_label=DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
            routing_tier=None,
            advisory_id=None,
            model_requested=None,
            model_executed=None,
            generated_utc=None,
            summary_line="未附加 AI 研判 · 仅展示确定性 Core 事实，不改变状态或风控。",
            grounded_thesis=None,
            contradictory_evidence=(),
            uncertainty_notes=(),
            failure_scenarios=(),
            conditional_playbook=None,
            referenced_numbers=(),
            rejection_note=cleaned_note,
        )

    if type(advisory) is not EventAdvisoryV2:
        raise BridgeError("UNIFIED_ADVISORY_INVALID")
    try:
        verified = validate_event_advisory_v2(advisory.to_json_object())
    except ValueError as exc:
        raise BridgeError("UNIFIED_ADVISORY_INVALID") from exc

    receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
    card_pub = receipt.get("source_publication_sha256")
    if (
        verified.source_card_id != card.get("card_id")
        or verified.symbol != card.get("symbol")
        or verified.core_market_status != card.get("market_status")
        or (card_pub is not None and verified.source_publication_sha256 != card_pub)
    ):
        raise BridgeError("UNIFIED_ADVISORY_BINDING_MISMATCH")
    if event is not None and (
        verified.event_id != event.event_id
        or verified.tick_utc != event.tick_utc
        or verified.source_publication_sha256 != event.source_publication_sha256
        or verified.source_card_id != event.source_card_id
        or verified.symbol != event.symbol
        or verified.core_market_status != event.market_status
    ):
        raise BridgeError("UNIFIED_ADVISORY_BINDING_MISMATCH")

    # Fallback advisory object -> deterministic fallback without AI claims
    if verified.verification_status != "VERIFIED" or verified.delivery_label != DELIVERY_LABEL_VERIFIED:
        return AdvisoryPanelView(
            state="FALLBACK",
            delivery_label=DELIVERY_LABEL_FALLBACK,
            routing_tier=verified.routing_tier,
            advisory_id=verified.advisory_id,
            model_requested=verified.model_requested,
            model_executed=verified.model_executed,
            generated_utc=verified.generated_utc,
            summary_line="AI 校验未通过或不可用 · 已降级至确定性核心卡片（不改变几何与资格）。",
            grounded_thesis=None,
            contradictory_evidence=(),
            uncertainty_notes=(),
            failure_scenarios=(),
            conditional_playbook=None,
            referenced_numbers=(),
            rejection_note=cleaned_note or verified.verification_status,
        )

    # Freshness / staleness enforcement
    gen_ms = utc_milliseconds(verified.generated_utc)
    card_eval_ms = card.get("evaluated_ms")
    episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
    expires_at_ms = episode.get("expires_at_ms")
    is_stale = False
    if type(card_eval_ms) is int and gen_ms < card_eval_ms:
        is_stale = True
    if type(expires_at_ms) is int and gen_ms >= expires_at_ms:
        is_stale = True
    if now_ms is not None:
        if gen_ms > now_ms or (now_ms - gen_ms) > max_advisory_age_ms:
            is_stale = True
    if is_stale:
        if stale_advisory_policy == "FALLBACK":
            return AdvisoryPanelView(
                state="FALLBACK",
                delivery_label=DELIVERY_LABEL_FALLBACK,
                routing_tier=verified.routing_tier,
                advisory_id=verified.advisory_id,
                model_requested=verified.model_requested,
                model_executed=verified.model_executed,
                generated_utc=verified.generated_utc,
                summary_line="AI 研判已过期（STALE）· 已忽略过期 AI 输出，回退至确定性核心卡片。",
                grounded_thesis=None,
                contradictory_evidence=(),
                uncertainty_notes=(),
                failure_scenarios=(),
                conditional_playbook=None,
                referenced_numbers=(),
            )
        raise BridgeError("UNIFIED_ADVISORY_STALE")

    thesis = redact_untrusted_text(verified.grounded_thesis)
    return AdvisoryPanelView(
        state="VERIFIED",
        delivery_label=DELIVERY_LABEL_VERIFIED,
        routing_tier=verified.routing_tier,
        advisory_id=verified.advisory_id,
        model_requested=verified.model_requested,
        model_executed=verified.model_executed,
        generated_utc=verified.generated_utc,
        summary_line=thesis,
        grounded_thesis=thesis,
        contradictory_evidence=tuple(redact_untrusted_text(item) for item in verified.contradictory_evidence),
        uncertainty_notes=tuple(redact_untrusted_text(item) for item in verified.uncertainty_notes),
        failure_scenarios=tuple(redact_untrusted_text(item) for item in verified.failure_scenarios),
        conditional_playbook=redact_untrusted_text(verified.conditional_playbook),
        referenced_numbers=tuple((ref.field, ref.value) for ref in verified.referenced_numbers),
    )


def build_unified_opportunity_view(
    card: Mapping,
    *,
    market_context: Mapping | None = None,
    event: CandidateEventV1 | None = None,
    advisory: EventAdvisoryV2 | None = None,
    delivery_label: str | None = None,
    advisory_note: str | None = None,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    authoritative_policy: AdvisoryEligibilityPolicyV1 | None = None,
    sizing: PositionSizingV1 | None = None,
    assessment: OpportunityAssessmentV1 | None = None,
    risk_policy: OwnerRiskPolicy | None = None,
    instrument_leverage: Decimal | str | None = None,
    atr_4h: Decimal | str | None = None,
    router_state: Mapping | None = None,
    exit_fractions: Mapping[str, Decimal | str] | Sequence[tuple[str, Decimal | str]] | None = None,
    runner_note: str | None = None,
    revision: int | None = None,
    symbols: Sequence[str] = SYMBOLS,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
    max_advisory_age_ms: int = DEFAULT_MAX_ADVISORY_AGE_MS,
    stale_advisory_policy: Literal["REJECT", "FALLBACK"] = "REJECT",
    is_historical_demo: bool = False,
) -> UnifiedOpportunityViewV1:
    """Build a fail-closed, typed UnifiedOpportunityViewV1 from deterministic Core and verified AI."""
    if not isinstance(card, Mapping):
        raise BridgeError("INVALID_CARD_SCHEMA")
    if type(is_historical_demo) is not bool:
        raise BridgeError("INVALID_HISTORICAL_FLAG")
    if stale_advisory_policy not in ("REJECT", "FALLBACK"):
        raise BridgeError("INVALID_STALE_ADVISORY_POLICY")
    if type(max_advisory_age_ms) is not int or max_advisory_age_ms <= 0:
        raise BridgeError("INVALID_ADVISORY_AGE_LIMIT")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise BridgeError("INVALID_CARD_REVISION")
    if sizing is not None and type(sizing) is not PositionSizingV1:
        raise BridgeError("INVALID_POSITION_SIZING")
    if assessment is not None and type(assessment) is not OpportunityAssessmentV1:
        raise BridgeError("INVALID_OPPORTUNITY_ASSESSMENT")
    if risk_policy is not None and type(risk_policy) is not OwnerRiskPolicy:
        raise BridgeError("INVALID_RISK_POLICY")

    # Authoritative qualification & metadata binding check (never bypassed)
    try:
        require_advisory_metadata_binding(
            advisory_metadata,
            card=card,
            event=event,
            now_ms=now_ms,
            expected_policy_version=expected_policy_version,
            authoritative_policy=authoritative_policy,
            sizing=sizing,
        )
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc

    evidence = card_evidence(card)
    status = card.get("market_status")
    if not isinstance(status, str) or status not in KNOWN_CARD_STATUSES:
        raise BridgeError("INVALID_CARD_STATUS")
    card_id = card.get("card_id")
    symbol = card.get("symbol")
    if not isinstance(card_id, str) or not card_id or not isinstance(symbol, str) or not symbol:
        raise BridgeError("INVALID_CARD_SCHEMA")
    raw_plan = card.get("plan")
    if raw_plan is not None and not isinstance(raw_plan, Mapping):
        raise BridgeError("INVALID_CARD_SCHEMA")
    raw_reasons = card.get("reasons")
    if raw_reasons is not None and not isinstance(raw_reasons, (list, tuple)):
        raise BridgeError("INVALID_CARD_SCHEMA")

    # Event + market_context binding verification
    if event is not None:
        try:
            require_event_card_binding(event, card, market_context)
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
        validated_context = market_context
    elif market_context is not None:
        try:
            validated_context = validate_query_response(
                market_context, card=card, card_lane=evidence, symbols=symbols,
            )
        except ContextValidationError as exc:
            raise BridgeError("CONTEXT_INVALID") from exc
    else:
        validated_context = None

    # Validate sizing matches card symbol if supplied
    if sizing is not None and sizing.symbol not in (None, symbol):
        raise BridgeError("SIZING_SYMBOL_MISMATCH")

    # Validate assessment matches card if supplied
    if assessment is not None and (
        assessment.symbol != symbol or assessment.source_card_id != card_id
    ):
        raise BridgeError("ASSESSMENT_CARD_MISMATCH")

    base_asset, quote_asset = _split_symbol(symbol)
    episode = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
    receipt = card.get("evaluation_receipt") if isinstance(card.get("evaluation_receipt"), Mapping) else {}
    plan = raw_plan if isinstance(raw_plan, Mapping) else {}

    ep_id = card.get("episode_id") or episode.get("episode_id")
    ep_id = ep_id if isinstance(ep_id, str) and ep_id else None
    pub_sha = receipt.get("source_publication_sha256")
    pub_sha = pub_sha if isinstance(pub_sha, str) and _SHA256_RE.fullmatch(pub_sha) else None
    candidate_id = (
        advisory_metadata.candidate_id
        if advisory_metadata is not None and advisory_metadata.candidate_id is not None
        else card.get("opportunity_id") or card_id
    )

    direction = plan.get("direction") or episode.get("direction")
    if direction not in ("LONG", "SHORT"):
        direction = None

    evaluated_ms = card.get("evaluated_ms") if positive_timestamp(card.get("evaluated_ms")) else None
    as_of_raw = source_as_of(card)
    source_as_of_ms = as_of_raw if positive_timestamp(as_of_raw) else None
    expires_at_ms = episode.get("expires_at_ms") if positive_timestamp(episode.get("expires_at_ms")) else None

    is_expired = is_historical_demo or (
        now_ms is not None and expires_at_ms is not None and now_ms >= expires_at_ms
    )
    is_terminal = status in TERMINAL_MARKET_STATUSES or is_expired

    # State-writing actions strictly forbidden for historical/demo, synthetic, expired, or terminal cards
    allow_state_writing_actions = (
        not is_historical_demo
        and evidence == "GENUINE"
        and not is_terminal
        and not is_expired
        and status in ("WATCH", "EXECUTABLE")
        and ep_id is not None
        and expires_at_ms is not None
    )

    # Entry band vs single reference entry (preserve exact decimal precision)
    entry_fill = _exact_decimal_str(plan.get("entry_fill"))
    entry_low = _exact_decimal_str(plan.get("entry_low"))
    entry_high = _exact_decimal_str(plan.get("entry_high"))
    low_dec = _parse_decimal(entry_low)
    high_dec = _parse_decimal(entry_high)
    is_entry_band = low_dec is not None and high_dec is not None and low_dec != high_dec

    if entry_fill is not None:
        entry_reference = entry_fill
        entry_kind = "FILL"
    elif entry_low is not None and entry_high is not None and low_dec == high_dec:
        entry_reference = entry_low
        entry_kind = "REFERENCE"
    elif direction == "LONG" and entry_high is not None:
        entry_reference = entry_high
        entry_kind = "BAND" if is_entry_band else "REFERENCE"
    elif direction == "SHORT" and entry_low is not None:
        entry_reference = entry_low
        entry_kind = "BAND" if is_entry_band else "REFERENCE"
    else:
        entry_reference = entry_low or entry_high
        entry_kind = "BAND" if is_entry_band else ("REFERENCE" if entry_reference is not None else "UNAVAILABLE")

    hard_stop = _exact_decimal_str(plan.get("hard_stop"))
    invalidation_price = _exact_decimal_str(plan.get("invalidation_price"))
    if hard_stop is not None and invalidation_price is not None:
        if hard_stop == invalidation_price or plan.get("stop_semantics") == "INVALIDATION_ALIASED_AS_HARD_STOP":
            stop_semantics = "SAME_LEVEL_INVALIDATION_AS_HARD_STOP"
        else:
            stop_semantics = "DISTINCT_HARD_STOP_AND_INVALIDATION"
    elif hard_stop is not None:
        stop_semantics = "HARD_STOP_ONLY"
    elif invalidation_price is not None:
        stop_semantics = "INVALIDATION_ONLY"
    else:
        stop_semantics = "UNAVAILABLE"
    effective_stop_str = hard_stop if hard_stop is not None else invalidation_price
    entry_dec = _parse_decimal(entry_reference)
    stop_dec = _parse_decimal(effective_stop_str)

    stop_distance_pct = None
    risk_distance_dec = None
    if entry_dec is not None and stop_dec is not None and entry_dec > 0:
        if direction == "LONG":
            risk_distance_dec = entry_dec - stop_dec
        elif direction == "SHORT":
            risk_distance_dec = stop_dec - entry_dec
        else:
            risk_distance_dec = (entry_dec - stop_dec).copy_abs()
        if risk_distance_dec is not None and risk_distance_dec > 0:
            with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
                stop_distance_pct = _format_signed_pct((stop_dec - entry_dec) / entry_dec)

    # Targets & actual weighted exit fractions (no hardcoded fractions!)
    targets_raw = [row for row in (plan.get("targets") or ()) if isinstance(row, Mapping)]
    fractions_map = _extract_exit_fractions(targets_raw, exit_fractions)
    # Core publishes its B2 exit policy as an ordered TP1–TP3 vector.
    core_fractions = plan.get("partial_exit_fractions")
    if (
        exit_fractions is None
        and not fractions_map
        and plan.get("schema") == "B2_MARKET_PLAN_V1"
        and isinstance(core_fractions, (list, tuple))
        and len(core_fractions) == 3
    ):
        fractions_map = _extract_exit_fractions(
            targets_raw, tuple(zip(("TP1", "TP2", "TP3"), core_fractions, strict=True)),
        )
    target_views: list[TargetLevelView] = []
    first_net_r: str | None = None

    for row in targets_raw:
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        price_str = _exact_decimal_str(row.get("price"))
        net_r_str = _exact_decimal_str(row.get("net_r"))
        if first_net_r is None and net_r_str is not None:
            first_net_r = net_r_str
        gross_r_str = None
        price_dec = _parse_decimal(price_str)
        if price_dec is not None and entry_dec is not None and risk_distance_dec is not None and risk_distance_dec > 0:
            with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
                if direction == "SHORT":
                    gross_val = (entry_dec - price_dec) / risk_distance_dec
                else:
                    gross_val = (price_dec - entry_dec) / risk_distance_dec
                if gross_val.is_finite():
                    gross_r_str = format(gross_val.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN), "f")
        reason = str(row["reason"]) if isinstance(row.get("reason"), str) and row["reason"] else None
        target_views.append(
            TargetLevelView(
                label=label,
                price=price_str,
                net_r=net_r_str,
                gross_r=gross_r_str,
                exit_fraction=fractions_map.get(label),
                reason=reason,
            )
        )

    # Build weighted exit allocation bar and scenarios ONLY when actual fractions exist
    assigned_segments: list[tuple[str, Decimal]] = []
    assigned_target_r: list[tuple[str, Decimal, Decimal]] = []
    for tv in target_views:
        if tv.exit_fraction is not None:
            assigned_segments.append((tv.label, tv.exit_fraction))
            r_for_scen = _parse_decimal(tv.gross_r)
            if r_for_scen is not None:
                assigned_target_r.append((tv.label, tv.exit_fraction, r_for_scen))

    if assigned_segments:
        total_assigned = sum((frac for _, frac in assigned_segments), Decimal(0))
        runner_frac = Decimal(1) - total_assigned
        segments_for_bar = list(assigned_segments)
        if runner_frac > 0:
            segments_for_bar.append(("尾仓", runner_frac))
        else:
            runner_frac = None
        weighted_segments = _proportional_weights(segments_for_bar)

        scenarios: list[WeightedExitScenarioView] = []
        if len(assigned_target_r) == len(assigned_segments):
            scenarios.append(WeightedExitScenarioView("直接触及止损/失效位", Decimal("-1.00")))
            cum_realized = Decimal(0)
            cum_frac = Decimal(0)
            hit_labels: list[str] = []
            for label, frac, gross_r in assigned_target_r:
                cum_realized += frac * gross_r
                cum_frac += frac
                hit_labels.append(label)
                remaining = Decimal(1) - cum_frac
                if remaining > 0:
                    scen_r = cum_realized - remaining * Decimal(1)
                    rem_name = "尾仓" if label == assigned_target_r[-1][0] and runner_frac is not None else "余仓"
                    scenarios.append(
                        WeightedExitScenarioView(f"{'/'.join(hit_labels)} 后{rem_name}止损", scen_r)
                    )
                else:
                    scenarios.append(
                        WeightedExitScenarioView(f"全部达成（{'/'.join(hit_labels)}）", cum_realized)
                    )
        exit_allocation = ExitAllocationView(
            available=True,
            segments=weighted_segments,
            runner_fraction=runner_frac,
            runner_note=redact_untrusted_text(runner_note) if isinstance(runner_note, str) and runner_note.strip() else None,
            scenarios=tuple(scenarios),
        )
    else:
        exit_allocation = ExitAllocationView(
            available=False,
            segments=(),
            runner_fraction=None,
            runner_note=None,
            scenarios=(),
        )

    # Net planned R (strictly from Core net_r or assessment.rr_net_of_cost — never gross R)
    net_planned_r = first_net_r
    if net_planned_r is None and assessment is not None and assessment.rr_net_of_cost is not None:
        net_planned_r = _exact_decimal_str(assessment.rr_net_of_cost)

    # Market state & risk summary
    market_state = _extract_market_state(
        card,
        validated_context,
        entry_dec=entry_dec,
        stop_dec=stop_dec,
        atr_4h_override=atr_4h,
        router_state=router_state,
    )
    risk = _extract_risk_summary(
        card,
        base_asset,
        advisory_metadata=advisory_metadata,
        sizing=sizing,
        risk_policy=risk_policy,
        instrument_leverage=instrument_leverage,
    )

    # Bind optional EventAdvisoryV2 (never modifies geometry/qualification/risk/lifecycle)
    advisory_panel = _bind_advisory_panel(
        card,
        event=event,
        advisory=advisory,
        delivery_label=delivery_label,
        advisory_note=advisory_note,
        now_ms=now_ms,
        max_advisory_age_ms=max_advisory_age_ms,
        stale_advisory_policy=stale_advisory_policy,
    )

    strategy_id = (
        advisory_metadata.strategy_id
        if advisory_metadata is not None
        else str(card.get("strategy_id") or card.get("strategy") or "UNAVAILABLE")
    )
    strategy_version = (
        advisory_metadata.strategy_version
        if advisory_metadata is not None
        else (str(card["strategy_version"]) if card.get("strategy_version") is not None else None)
    )
    horizon_lane = (
        advisory_metadata.horizon_lane
        if advisory_metadata is not None
        else (
            card.get("horizon_lane")
            if isinstance(card.get("horizon_lane"), str)
            else (episode.get("horizon_lane") if isinstance(episode.get("horizon_lane"), str) else None)
        )
    )

    # Assemble visible critical notices (top banner — never hidden inside collapsed panels!)
    notices: list[str] = []
    if is_historical_demo:
        notices.append("历史已过期 · 非实时信号 · 禁止写状态操作")
    if evidence == "SYNTHETIC":
        notices.append("演练 SYNTHETIC · NOT_A_REAL_TRADE_SIGNAL")
    if status == "INVALID":
        notices.append("信号已失效（INVALID · 终态）")
    elif is_expired and not is_historical_demo:
        notices.append("候选已过到期时间（EXPIRED · 终态）")
    if advisory_metadata is not None:
        if advisory_metadata.economic_status == "UNVALIDATED":
            notices.append(ECONOMIC_STATUS_BADGE_LABELS["UNVALIDATED"])
        elif advisory_metadata.economic_status == "FROZEN_CONTROL":
            notices.append(ECONOMIC_STATUS_BADGE_LABELS["FROZEN_CONTROL"])
        elif advisory_metadata.economic_status == "ECONOMICALLY_QUALIFIED":
            notices.append(ECONOMIC_STATUS_BADGE_LABELS["ECONOMICALLY_QUALIFIED"])
        notices.append(ADVISORY_ELIGIBILITY_LABELS[advisory_metadata.advisory_eligibility])
        for tag in advisory_metadata.conflict_tags:
            notices.append(f"跨周期冲突：{tag}")
    if risk.sizing_status != "OK":
        reason_frag = f"（{risk.sizing_reason_code}）" if risk.sizing_reason_code else ""
        notices.append(f"仓位未分配{reason_frag}")
    if advisory_panel.state == "FALLBACK":
        notices.append(advisory_panel.delivery_label)
    elif advisory_panel.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        notices.append(DELIVERY_LABEL_AI_DISABLED)
    notices.append("TRADE=DISABLED · 零自动下单")

    reasons = tuple(r for r in (raw_reasons or ()) if isinstance(r, str) and r.strip())
    primary_reason = reasons[0] if reasons else None
    policy = card.get("policy") if isinstance(card.get("policy"), Mapping) else {}
    blocker_actual_r = blocker_required_r = None
    if primary_reason == "FIRST_OBSTACLE_ROOM_INSUFFICIENT":
        blocker_actual_r = _exact_decimal_str(plan.get("first_obstacle_after_cost_r"))
        blocker_required_r = _exact_decimal_str(policy.get("min_obstacle_after_cost_r"))
    elif primary_reason == "TP1_AFTER_COST_R_INSUFFICIENT":
        blocker_actual_r = next((target.net_r for target in target_views if target.label == "TP1"), None)
        blocker_required_r = _exact_decimal_str(policy.get("min_tp1_after_cost_r"))

    mark_price = None
    if status == "INVALID":
        context = card.get("card_context")
        mark = context.get("mark") if isinstance(context, Mapping) else None
        values = mark.get("values") if isinstance(mark, Mapping) else None
        price = _parse_decimal(values.get("markPrice")) if isinstance(values, Mapping) else None
        if price is not None and price > 0:
            mark_price = _exact_decimal_str(values["markPrice"])

    return UnifiedOpportunityViewV1(
        symbol=symbol,
        base_asset=base_asset,
        quote_asset=quote_asset,
        card_id=card_id,
        episode_id=ep_id,
        candidate_id=candidate_id,
        source_publication_sha256=pub_sha,
        revision=revision,
        evidence_lane=evidence,
        raw_evidence=str(card.get("evidence", "")),
        is_historical_demo=is_historical_demo,
        is_expired=is_expired,
        is_terminal=is_terminal,
        allow_state_writing_actions=allow_state_writing_actions,
        market_status=status,
        direction=direction,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        horizon_lane=horizon_lane,
        policy_version=advisory_metadata.policy_version if advisory_metadata is not None else None,
        advisory_eligibility=advisory_metadata.advisory_eligibility if advisory_metadata is not None else None,
        economic_status=advisory_metadata.economic_status if advisory_metadata is not None else None,
        conflict_tags=advisory_metadata.conflict_tags if advisory_metadata is not None else (),
        conflicting_opportunity_ids=(
            advisory_metadata.conflicting_opportunity_ids if advisory_metadata is not None else ()
        ),
        critical_notices=tuple(notices),
        reasons=reasons,
        evaluated_ms=evaluated_ms,
        source_as_of_ms=source_as_of_ms,
        expires_at_ms=expires_at_ms,
        entry_reference=entry_reference,
        entry_low=entry_low,
        entry_high=entry_high,
        is_entry_band=is_entry_band,
        hard_stop=hard_stop,
        invalidation_price=invalidation_price,
        stop_distance_pct=stop_distance_pct,
        unit_stop_loss_usdt=_exact_decimal_str(plan.get("unit_stop_loss_usdt")),
        net_planned_r=net_planned_r,
        targets=tuple(target_views),
        exit_allocation=exit_allocation,
        market_state=market_state,
        risk=risk,
        advisory=advisory_panel,
        entry_kind=entry_kind,
        stop_semantics=stop_semantics,
        source_schema=card.get("schema") if isinstance(card.get("schema"), str) else None,
        blocker_actual_r=blocker_actual_r,
        blocker_required_r=blocker_required_r,
        confirmation_line=(
            _exact_decimal_str(episode.get("confirmation_line")) if not card.get("trigger") else None
        ),
        invalidation_observed_price=mark_price,
    )
