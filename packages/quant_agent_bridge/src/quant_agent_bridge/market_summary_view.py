"""Typed, fail-closed four-hour ALL-SYMBOL market overview aggregator.

Builds one deterministic multi-symbol 4H market overview from already-collected
same-publication scan artifacts without extra network requests or per-symbol LLM
calls. Explicitly separates B2-only vs multi-horizon assessment coverage, never
infers NO_SETUP from missing/unassessed symbols, never carries stale prices
forward as fresh, and represents partial or zero valid facts truthfully.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from itertools import pairwise
from typing import Literal

from quant_core.collector import GENUINE, ORIGIN_GENUINE
from quant_core.model import Bar, digest
from quant_core.rolling_cache import BASES as CACHE_BASES
from quant_core.rolling_cache import WriteBar
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

from .context_reader import ContextValidationError, extract_verified_atr, validate_query_response
from .facade import BridgeError, card_evidence, positive_timestamp
from .unified_opportunity_view import (
    EXCHANGE_OI_PROVENANCE,
    OBSERVED_QUOTE_SOURCE,
    _exact_decimal_str,
    _format_signed_pct,
    _observed_open_interest,
    _observed_quote_spread,
    _parse_decimal,
    format_tick_decimal,
)

SUMMARY_VIEW_SCHEMA = "QUANT_MARKET_SUMMARY_VIEW_V1"
SUMMARY_CADENCE_MS = 14_400_000
SUMMARY_MAX_AGE_MS = 240_000
INSPECTION_HISTORY_BARS = 6
HISTORY_FRAME_MS = {"4h": SUMMARY_CADENCE_MS, "1h": 3_600_000, "15m": 900_000}
SUPPORTED_SUMMARY_SYMBOLS: tuple[str, ...] = DAILY_USE_SYMBOLS

SummarySymbolDisposition = Literal[
    "EXECUTABLE",
    "WATCH",
    "NO_SETUP",
    "INVALID",
    "SOURCE_BLOCKED",
    "NOT_EVALUATED",
    "MISSING_DATA",
    "INVALID_DATA",
    "UNSUPPORTED_DATA",
]

HorizonCoverageStatus = Literal[
    "B2_ONLY",
    "MULTI_HORIZON_PARTIAL",
    "MULTI_HORIZON_COMPLETE",
]

SummaryCoverageStatus = Literal[
    "COMPLETE",
    "PARTIAL",
    "ZERO_VALID_FACTS",
]

_DIGEST_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_ROUTINE_WATCH = frozenset({
    "INDEPENDENT_15M_PENDING",
    "WICK_ONLY_BREAKOUT",
    "TRIGGER_BODY_NOT_CONFIRMED",
    "OUTSIDE_ENTRY_ZONE",
})

SUMMARY_REASON_LABELS: dict[str, str] = {
    "NO_FAMILY_MATCH": "暂无有效形态",
    "NO_SETUP_CLEAN": "暂无有效形态",
    "REGIME_NOT_DIRECTIONAL": "4H 方向不明",
    "ONE_HOUR_TREND_NOT_ALIGNED": "1H 趋势未对齐",
    "INDEPENDENT_15M_PENDING": "等待15分钟触发确认",
    "SIGNAL_K_TOO_OLD_FOR_INDEPENDENT_TRIGGER": "信号K线已过触发窗口",
    "WICK_ONLY_BREAKOUT": "仅影线突破未确认",
    "REVISED_TRIGGER_WITHHELD": "触发K线修订暂缓",
    "TRIGGER_BODY_NOT_CONFIRMED": "触发实体未确认",
    "TRIGGER_DEADLINE_PASSED": "触发窗口已过",
    "TRIGGER_REVISION_CHANGED": "15分钟触发修订变动",
    "WAITING_TRIGGER": "等待触发确认",
    "FIVE_MINUTE_ADVERSE_MOMENTUM": "5分钟反向动量受阻",
    "OUTSIDE_ENTRY_ZONE": "价格偏离入场区间",
    "MISSED_NO_CHASE": "错过入场禁追",
    "REFERENCE_DEPTH_INSUFFICIENT": "参考深度不足",
    "QUOTE_DEPTH_INCONSISTENT": "盘口深度异常",
    "MARK_INDEX_BASIS_LIMIT": "标记/指数基差超限",
    "FIRST_OBSTACLE_ROOM_INSUFFICIENT": "首障碍净空间不足",
    "TP1_AFTER_COST_R_INSUFFICIENT": "扣费净盈亏比不足",
    "STRUCTURAL_INVALIDATION": "结构失效",
    "OPPOSING_4H_REGIME": "4H 方向反转失效",
    "TERMINAL_EPISODE": "信号已终态失效",
    "FEATURE_WARMUP": "指标热身不足",
    "EXPLICIT_STRATEGY_EVALUATION_REQUIRED": "待策略评估",
    "SYMBOL_ABSENT_FROM_SCAN": "本轮扫描缺失",
    "INVALID_CARD_EVIDENCE": "卡片证据无效",
    "SYNTHETIC_LANE_REJECTED": "演练样本已拒收",
    "MISSING_EVALUATION_RECEIPT": "缺少评估回执",
    "STALE_OR_UNBOUND_RECEIPT": "数据过期或未绑定",
    "LANE_PROVENANCE_MISMATCH": "证据通道不一致",
    "COLLECT_TIMEOUT": "数据采集超时",
    "SOURCE_BLOCKED": "数据源阻断",
    "TARGET_BEYOND_FIRST_OBSTACLE": "目标超出首道障碍",
    "FIRST_OBSTACLE_UNESTABLISHED": "首道障碍未建立",
    "PENDING_CONFIRMED_FEASIBILITY": "待触发后评估",
    "EPISODE_EXPIRED": "候选已到期",
    "4H_REGIME_PAUSED": "4H 方向待确认",
    "INSTRUMENT_TICK_CHANGED": "最小价位已变",
}


def translate_summary_reason(code: str | None) -> str | None:
    """Map raw strategy/summary reason code to concise user-facing Chinese text."""
    if not isinstance(code, str) or not code.strip():
        return None
    cleaned = code.strip()
    if cleaned in SUMMARY_REASON_LABELS:
        return SUMMARY_REASON_LABELS[cleaned]
    family, _, frame = cleaned.partition(":")
    label = {
        "FEATURE_WARMUP": "指标热身不足",
        "DATA_GAP": "K线缺口",
        "INVALID_ATR": "ATR 无效",
    }.get(family)
    if label:
        return f"{frame} {label}" if frame in ("5m", "15m", "1h", "4h", "1d") else label
    return "条件未满足"


def format_display_price(raw: str | Decimal | None) -> str:
    """Display-only UI price formatter; never mutates authoritative Decimal payloads.

    Examples:
        51155.00000000 -> 51,155.00
        1556.99000000  -> 1,556.99
        64.28000000    -> 64.28
        62.29800000    -> 62.298
        8.31210000     -> 8.3121
    """
    dec = _parse_decimal(raw)
    if dec is None:
        return "-"
    abs_val = dec.copy_abs()
    if abs_val >= Decimal("100"):
        quant, min_frac = Decimal("0.01"), 2
    elif abs_val >= Decimal("10"):
        quant, min_frac = Decimal("0.001"), 2
    elif abs_val >= Decimal("1"):
        quant, min_frac = Decimal("0.0001"), 2
    elif abs_val >= Decimal("0.01"):
        quant, min_frac = Decimal("0.0001"), 4
    else:
        quant, min_frac = Decimal("0.000001"), 4

    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        q = dec.quantize(quant, rounding=ROUND_HALF_EVEN)
    if q == 0 and dec != 0:
        return format_tick_decimal(raw, grouping=False)

    text = format(q, "f")
    sign = ""
    if text[0] in ("+", "-"):
        sign, text = text[0], text[1:]
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        while len(frac_part) > min_frac and frac_part.endswith("0"):
            frac_part = frac_part[:-1]
    else:
        int_part, frac_part = text, "0" * min_frac
    int_clean = int_part.lstrip("0") or "0"
    if len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean
    return f"{sign}{int_formatted}.{frac_part}" if frac_part else f"{sign}{int_formatted}"


@dataclass(frozen=True, slots=True)
class SummarySymbolRowV1:
    """One compact, truthful per-symbol overview row (exactly one per configured symbol)."""

    symbol: str
    disposition: SummarySymbolDisposition
    b2_market_status: str | None
    valid_fact: bool
    card_id: str | None
    latest_price: str | None
    price_source: str
    change_4h_pct: str | None
    change_4h_available: bool
    structure_bucket: Literal["UP", "DOWN", "RANGE", "TRANSITION", "UNAVAILABLE"]
    structure_label: str
    dominant_blocker: str | None
    funding_rate: str | None
    funding_provenance: str
    oi_status: str
    oi_delta_base: str | None
    atr_4h: str | None
    atr_1h: str | None
    atr_unit: str | None
    context_status: str
    missing_features: tuple[str, ...]
    horizon_candidate_count: int | None
    horizon_lanes_active: tuple[str, ...]
    coverage_note: str
    dominant_blocker_zh: str | None = None
    raw_reasons: tuple[str, ...] = ()
    direction: str | None = None
    watch_proximity_usdt: str | None = None
    spread_usdt: str | None = None
    liquidity_source: str = "UNAVAILABLE"
    oi_base: str | None = None
    oi_provenance: str = "UNAVAILABLE"
    daily_tone: str | None = None
    observed_oi_base: str | None = None
    observed_spread_usdt: str | None = None


@dataclass(frozen=True, slots=True)
class MarketStructureDistributionV1:
    """Count of configured symbols by causal market structure bucket (unit: symbols)."""

    up_symbols: int
    down_symbols: int
    range_symbols: int
    transition_symbols: int
    unavailable_symbols: int
    count_unit: Literal["symbols"] = "symbols"

    @property
    def bias_label(self) -> str:
        up, down, rng, trans = self.up_symbols, self.down_symbols, self.range_symbols, self.transition_symbols
        if up + down + rng + trans == 0:
            return "结构暂缺"
        if up > down and up >= rng and up >= trans:
            return "整体偏多" if down == 0 else "偏多分化"
        if down > up and down >= rng and down >= trans:
            return "整体偏空" if up == 0 else "偏空分化"
        if rng >= up and rng >= down and rng >= trans:
            return "以震荡为主"
        if trans > 0 and up == down:
            return "处于过渡期"
        return "多空分化"


@dataclass(frozen=True, slots=True)
class HorizonCountsV1:
    """Explicit multi-horizon candidate counts and coverage qualification."""

    coverage_status: HorizonCoverageStatus
    intraday_candidates: int | None
    swing_short_candidates: int | None
    swing_medium_candidates: int | None
    evaluated_symbols: tuple[str, ...]
    missing_symbols: tuple[str, ...]
    count_unit: Literal["candidates"] = "candidates"
    coverage_note: str = ""


@dataclass(frozen=True, slots=True)
class MarketSummaryViewV1:
    """Immutable typed view for rendering a native JSON 2.0 4H ALL-SYMBOL summary."""

    summary_id: str
    universe_digest: str
    tick_ms: int
    now_ms: int
    as_of_ms: int | None
    source_scan_id: int | None
    source_publication_sha256: str | None
    config_sha256: str | None
    evidence_lane: Literal["GENUINE", "SYNTHETIC"]
    configured_symbols: tuple[str, ...]
    coverage_status: SummaryCoverageStatus
    valid_fact_count: int
    deliverable_publication_ready: bool
    executable_count: int
    watch_count: int
    no_setup_count: int
    invalid_count: int
    source_blocked_count: int
    not_evaluated_count: int
    missing_or_invalid_count: int
    structure_distribution: MarketStructureDistributionV1
    horizon_counts: HorizonCountsV1
    rows: tuple[SummarySymbolRowV1, ...]
    deterministic_summary: str
    ai_summary_enabled: Literal[False] = False
    trade_execution_enabled: Literal[False] = False
    schema: Literal["QUANT_MARKET_SUMMARY_VIEW_V1"] = SUMMARY_VIEW_SCHEMA


def _extract_certified_4h_bar_prices(
    bar: object,
    *,
    expected_close_ms: int,
    as_of_ms: int,
    frame_ms: int = SUMMARY_CADENCE_MS,
) -> tuple[Decimal, Decimal] | None:
    """Validate one certified Core ``Bar`` or ``WriteBar`` for exact finalized 4H return."""
    if isinstance(bar, Bar):
        open_ms, close_ms = bar.open_ms, bar.end_ms
        if (
            type(open_ms) is not int
            or type(close_ms) is not int
            or close_ms != expected_close_ms
            or close_ms - open_ms != frame_ms
        ):
            return None
        source = bar.source
        if not isinstance(source, Mapping):
            return None
        if source.get("finality") != "COMPLETE":
            return None
        avail_ms = source.get("source_available_venue_ms")
        if type(avail_ms) is not int or not (close_ms <= avail_ms <= as_of_ms):
            return None
        opened = _parse_decimal(bar.open)
        closed = _parse_decimal(bar.close)
        if opened is None or closed is None or opened <= 0 or closed <= 0:
            return None
        return opened, closed

    if isinstance(bar, WriteBar):
        open_ms, close_ms, avail_ms = bar.open_ms, bar.close_ms, bar.available_ms
        if (
            frame_ms != SUMMARY_CADENCE_MS or bar.frame != "4h"
            or bar.basis not in CACHE_BASES
            or type(bar.source_sha) is not str
            or _DIGEST_RE.fullmatch(bar.source_sha) is None
            or type(bar.row_sha) is not str
            or _DIGEST_RE.fullmatch(bar.row_sha) is None
            or type(open_ms) is not int
            or type(close_ms) is not int
            or type(avail_ms) is not int
            or close_ms != expected_close_ms
            or close_ms - open_ms != SUMMARY_CADENCE_MS
            or not (close_ms <= avail_ms <= as_of_ms)
        ):
            return None
        opened = _parse_decimal(bar.open)
        closed = _parse_decimal(bar.close)
        if opened is None or closed is None or opened <= 0 or closed <= 0:
            return None
        return opened, closed

    return None


@dataclass(frozen=True, slots=True)
class ClosedPriceHistory:
    cutoff_ms: int
    published_ms: int
    points: tuple[tuple[int, Decimal], ...]


def project_closed_price_history(bars, *, cutoff_ms, published_ms, max_bars=INSPECTION_HISTORY_BARS, frame="4h"):
    """Take a bounded contiguous trade-candle window from a verified publication."""
    if (frame not in HISTORY_FRAME_MS or not positive_timestamp(cutoff_ms) or not positive_timestamp(published_ms)
            or cutoff_ms > published_ms or not isinstance(bars, (tuple, list))
            or type(max_bars) is not int or not INSPECTION_HISTORY_BARS <= max_bars <= 36):
        return None
    frame_ms = HISTORY_FRAME_MS[frame]
    expected_close = cutoff_ms - cutoff_ms % frame_ms
    if any(not isinstance(bar, Bar) or type(bar.end_ms) is not int for bar in bars):
        return None
    closed = [bar for bar in bars if bar.end_ms <= expected_close]
    if (len(closed) < INSPECTION_HISTORY_BARS
            or any(a.end_ms >= b.end_ms for a, b in pairwise(closed))):
        return None
    count = min(max_bars, len(closed))
    points = []
    for index, bar in enumerate(closed[-count:]):
        close_ms = expected_close - (count - 1 - index) * frame_ms
        prices = _extract_certified_4h_bar_prices(
            bar, expected_close_ms=close_ms, as_of_ms=published_ms, frame_ms=frame_ms)
        if prices is None or close_ms <= 0:
            return None
        opened, close = prices
        low, high = _parse_decimal(bar.low), _parse_decimal(bar.high)
        volume = _parse_decimal(bar.volume)
        if (low is None or high is None or volume is None or volume < 0
                or not 0 < low <= min(opened, close) <= max(opened, close) <= high
                or not -30 <= close.adjusted() <= 30):
            return None
        points.append((close_ms, close))
    if len({float(close) for _, close in points}) != len({close for _, close in points}):
        return None
    return ClosedPriceHistory(cutoff_ms, published_ms, tuple(points))


def extract_causal_4h_change_from_bars(
    bars_4h: Sequence,
    *,
    bar_cutoff_ms: int,
    as_of_ms: int,
    source_publication_sha256: str,
) -> dict | None:
    """Compute exact finalized 4H bar open-to-close return from certified causal bars.

    Accepts ONLY certified ``quant_core.model.Bar`` (requiring explicit
    ``source['finality'] == 'COMPLETE'`` and ``source['source_available_venue_ms']``)
    or ``quant_core.rolling_cache.WriteBar`` (requiring ``frame == '4h'``, certified
    ``basis``/digests, exact 4H width, and ``close_ms <= available_ms <= as_of_ms``).
    Rejects uncertified mappings, missing provenance/availability, wrong bar width,
    and unfinalized/late/stale/ambiguous bars fail-closed by returning ``None``.
    """
    if (
        isinstance(bars_4h, (str, bytes))
        or not isinstance(bars_4h, Sequence)
        or not positive_timestamp(bar_cutoff_ms)
        or not positive_timestamp(as_of_ms)
        or bar_cutoff_ms > as_of_ms
        or type(source_publication_sha256) is not str
        or _DIGEST_RE.fullmatch(source_publication_sha256) is None
    ):
        return None
    expected_close_ms = (bar_cutoff_ms // SUMMARY_CADENCE_MS) * SUMMARY_CADENCE_MS
    if expected_close_ms <= 0:
        return None
    matched: list[tuple[Decimal, Decimal]] = []
    for bar in bars_4h:
        prices = _extract_certified_4h_bar_prices(
            bar, expected_close_ms=expected_close_ms, as_of_ms=as_of_ms,
        )
        if prices is not None:
            matched.append(prices)
    if len(matched) != 1:
        return None
    opened, closed = matched[0]
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        ratio = (closed - opened) / opened
    return {
        "source_publication_sha256": source_publication_sha256,
        "bar_cutoff_ms": bar_cutoff_ms,
        "bar_close_ms": expected_close_ms,
        "ratio": format(ratio, "f"),
    }


def _structure_from_context_and_card(card: Mapping, ctx: Mapping | None) -> tuple[Literal["UP", "DOWN", "RANGE", "TRANSITION", "UNAVAILABLE"], str]:
    ctx_features = ctx.get("features") if isinstance(ctx, Mapping) and isinstance(ctx.get("features"), Mapping) else {}
    regime_blk = ctx_features.get("regime") if isinstance(ctx_features.get("regime"), Mapping) else None
    if regime_blk and regime_blk.get("status") == "OK":
        raw_reg = (regime_blk.get("values") or {}).get("regime_1d_4h", "")
        if "|" in raw_reg:
            d1_raw, h4_raw = raw_reg.split("|", 1)
            d1 = d1_raw.removeprefix("1D_")
            h4 = h4_raw.removeprefix("4H_")
            reg_map = {"UP": "上行", "DOWN": "下行", "RANGE": "震荡", "TRANSITION": "过渡"}
            if d1 == "UP" and h4 == "UP":
                return "UP", "1D/4H 多头"
            if d1 == "DOWN" and h4 == "DOWN":
                return "DOWN", "1D/4H 空头"
            if h4 in ("UP", "DOWN", "RANGE", "TRANSITION"):
                bucket: Literal["UP", "DOWN", "RANGE", "TRANSITION", "UNAVAILABLE"] = h4  # type: ignore[assignment]
                return bucket, f"1D{reg_map.get(d1, d1)}/4H{reg_map.get(h4, h4)}"
    four = card.get("current_regime_4h") if isinstance(card.get("current_regime_4h"), Mapping) else {}
    state = four.get("state")
    if state in ("UP", "DOWN", "RANGE", "TRANSITION"):
        label = {"UP": "4H 多头", "DOWN": "4H 空头", "RANGE": "4H 震荡", "TRANSITION": "4H 过渡"}[state]
        return state, label  # type: ignore[return-value]
    return "UNAVAILABLE", "未提供"


def _dominant_blocker(card: Mapping, disposition: SummarySymbolDisposition, error_reason: str | None) -> str | None:
    if error_reason:
        return error_reason
    reasons = [str(r) for r in (card.get("reasons") or ()) if isinstance(r, str) and r.strip()]
    if not reasons:
        return None
    if disposition == "WATCH":
        non_routine = [r for r in reasons if r not in _ROUTINE_WATCH]
        return non_routine[0] if non_routine else reasons[0]
    if disposition == "EXECUTABLE":
        return None
    return reasons[0]


def _extract_price(card: Mapping) -> tuple[str | None, str]:
    card_ctx = card.get("card_context") if isinstance(card.get("card_context"), Mapping) else {}
    mark = (card_ctx.get("mark") or {}).get("values") if isinstance(card_ctx.get("mark"), Mapping) else {}
    quote = (card_ctx.get("quote") or {}).get("values") if isinstance(card_ctx.get("quote"), Mapping) else {}
    mark_price = _exact_decimal_str(mark.get("markPrice")) if isinstance(mark, Mapping) else None
    if mark_price is not None and (_parse_decimal(mark_price) or Decimal(0)) > 0:
        return mark_price, "MARK_PRICE"
    bid = _exact_decimal_str(quote.get("bidPrice")) if isinstance(quote, Mapping) else None
    ask = _exact_decimal_str(quote.get("askPrice")) if isinstance(quote, Mapping) else None
    bid_d, ask_d = _parse_decimal(bid), _parse_decimal(ask)
    if bid_d is not None and ask_d is not None and bid_d > 0 and ask_d > 0:
        with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
            mid = (bid_d + ask_d) / Decimal(2)
            return format(mid, "f"), "QUOTE_MID"
    if bid_d is not None and bid_d > 0:
        return bid, "QUOTE_BID"
    return None, "UNAVAILABLE"


def _parse_horizon_assessment(
    horizon_assessment: Mapping | None,
    *,
    configured_symbols: tuple[str, ...],
    publication_sha: str | None,
) -> tuple[HorizonCountsV1, dict[str, dict]]:
    if horizon_assessment is None:
        return (
            HorizonCountsV1(
                coverage_status="B2_ONLY",
                intraday_candidates=None,
                swing_short_candidates=None,
                swing_medium_candidates=None,
                evaluated_symbols=(),
                missing_symbols=configured_symbols,
                coverage_note="仅基础 B2 评估（多周期策略未运行，覆盖不完整，不推断多周期无机会）",
            ),
            {},
        )
    if not isinstance(horizon_assessment, Mapping):
        raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")
    ha_pub = horizon_assessment.get("source_publication_sha256")
    if ha_pub is not None:
        if type(ha_pub) is not str or _DIGEST_RE.fullmatch(ha_pub) is None:
            raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")
        if publication_sha is not None and ha_pub != publication_sha:
            raise BridgeError("SUMMARY_MIXED_PUBLICATION")
    raw_eval = horizon_assessment.get("evaluated_symbols") or ()
    if isinstance(raw_eval, str) or not isinstance(raw_eval, Sequence):
        raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")
    eval_set = {s for s in raw_eval if isinstance(s, str) and s in configured_symbols}
    evaluated = tuple(s for s in configured_symbols if s in eval_set)
    missing = tuple(s for s in configured_symbols if s not in eval_set)
    by_sym_raw = horizon_assessment.get("by_symbol") or {}
    if not isinstance(by_sym_raw, Mapping):
        raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")
    by_symbol: dict[str, dict] = {}
    for sym in evaluated:
        entry = by_sym_raw.get(sym)
        if isinstance(entry, Mapping):
            by_symbol[sym] = dict(entry)
        else:
            by_symbol[sym] = {"candidates": [], "candidate_count": 0}
    lane_counts = horizon_assessment.get("lane_counts") or {}
    if not isinstance(lane_counts, Mapping):
        raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")

    def _lane_count(name: str) -> int | None:
        val = lane_counts.get(name)
        if val is None:
            return None
        if type(val) is not int or val < 0:
            raise BridgeError("SUMMARY_HORIZON_ASSESSMENT_INVALID")
        return val

    raw_status = horizon_assessment.get("coverage_status")
    if not evaluated:
        cov_status: HorizonCoverageStatus = "B2_ONLY"
        note = "仅基础 B2 评估（多周期策略未覆盖任何标的）"
    elif len(evaluated) == len(configured_symbols) and raw_status == "MULTI_HORIZON_COMPLETE":
        cov_status = "MULTI_HORIZON_COMPLETE"
        note = f"多周期策略完整评估（{len(evaluated)}/{len(configured_symbols)} 标的）"
    else:
        cov_status = "MULTI_HORIZON_PARTIAL"
        note = f"多周期策略覆盖不完整（已评估 {len(evaluated)}/{len(configured_symbols)} 标的，未覆盖标的不推断为 NO_SETUP）"

    return (
        HorizonCountsV1(
            coverage_status=cov_status,
            intraday_candidates=_lane_count("INTRADAY") if evaluated else None,
            swing_short_candidates=_lane_count("SWING_SHORT") if evaluated else None,
            swing_medium_candidates=_lane_count("SWING_MEDIUM") if evaluated else None,
            evaluated_symbols=evaluated,
            missing_symbols=missing,
            coverage_note=note,
        ),
        by_symbol,
    )


def build_market_summary_view(
    *,
    configured_symbols: Sequence[str] = SYMBOLS,
    tick_ms: int,
    now_ms: int,
    cards: Sequence[Mapping] = (),
    contexts_by_symbol: Mapping[str, Mapping] | None = None,
    symbol_errors: Mapping[str, str] | None = None,
    causal_4h_change_by_symbol: Mapping[str, Mapping] | None = None,
    horizon_assessment: Mapping | None = None,
    expected_publication_sha256: str | None = None,
    config_sha256: str | None = None,
    allow_synthetic: bool = False,
    ai_summary_enabled: bool = False,
    latest_in_window: bool = False,
) -> MarketSummaryViewV1:
    """Aggregate one truthful, same-publication 4H ALL-SYMBOL market summary view."""
    if ai_summary_enabled is not False:
        raise BridgeError("MARKET_SUMMARY_AI_DEFAULT_OFF")
    if type(allow_synthetic) is not bool or type(latest_in_window) is not bool:
        raise BridgeError("SUMMARY_INVALID_ARGS")
    if isinstance(configured_symbols, (str, bytes)) or not isinstance(configured_symbols, Sequence):
        raise BridgeError("SUMMARY_UNIVERSE_INVALID")
    universe = tuple(configured_symbols)
    if (
        not universe
        or len(set(universe)) != len(universe)
        or any(type(s) is not str or s not in SUPPORTED_SUMMARY_SYMBOLS for s in universe)
    ):
        raise BridgeError("SUMMARY_UNIVERSE_INVALID")
    if type(tick_ms) is not int or tick_ms <= 0 or tick_ms % SUMMARY_CADENCE_MS != 0:
        raise BridgeError("SUMMARY_TICK_BINDING")
    max_tick_age = SUMMARY_CADENCE_MS + SUMMARY_MAX_AGE_MS if latest_in_window else SUMMARY_MAX_AGE_MS
    if type(now_ms) is not int or not tick_ms <= now_ms <= tick_ms + max_tick_age:
        raise BridgeError("SUMMARY_SCAN_STALE")
    if expected_publication_sha256 is not None and (
        type(expected_publication_sha256) is not str or _DIGEST_RE.fullmatch(expected_publication_sha256) is None
    ):
        raise BridgeError("SUMMARY_PUBLICATION_INVALID")
    if config_sha256 is not None and (
        type(config_sha256) is not str or _DIGEST_RE.fullmatch(config_sha256) is None
    ):
        raise BridgeError("SUMMARY_CONFIG_INVALID")

    errors_map = dict(symbol_errors or {})
    contexts_map = dict(contexts_by_symbol or {})
    change_map = dict(causal_4h_change_by_symbol or {})

    seen_symbols: set[str] = set()
    cards_by_symbol: dict[str, Mapping] = {}
    for card in cards:
        if not isinstance(card, Mapping):
            raise BridgeError("SUMMARY_CARD_INVALID")
        sym = card.get("symbol")
        if type(sym) is not str or sym not in universe:
            raise BridgeError("SUMMARY_UNAPPROVED_SYMBOL")
        if sym in seen_symbols:
            raise BridgeError("SUMMARY_DUPLICATE_SYMBOL")
        seen_symbols.add(sym)
        cards_by_symbol[sym] = card

    # Validate same-publication and lane consistency across all valid cards
    valid_cards: dict[str, Mapping] = {}
    invalid_card_reasons: dict[str, str] = {}
    publications: set[tuple[int, str]] = set()
    evidence_lanes: set[str] = set()
    as_of_stamps: list[int] = []

    for sym, card in cards_by_symbol.items():
        try:
            lane = card_evidence(card)
        except BridgeError:
            invalid_card_reasons[sym] = "INVALID_CARD_EVIDENCE"
            continue
        if lane != "GENUINE" and not allow_synthetic:
            invalid_card_reasons[sym] = "SYNTHETIC_LANE_REJECTED"
            continue
        receipt = card.get("evaluation_receipt")
        if not isinstance(receipt, Mapping):
            invalid_card_reasons[sym] = "MISSING_EVALUATION_RECEIPT"
            continue
        visible = receipt.get("source_published_venue_ms")
        cutoff = receipt.get("bar_cutoff_venue_ms")
        stamp = card.get("evaluated_ms")
        scan_id = receipt.get("source_scan_id")
        pub_sha = receipt.get("source_publication_sha256")
        if (
            type(cutoff) is not int
            or type(visible) is not int
            or type(stamp) is not int
            or type(scan_id) is not int
            or scan_id <= 0
            or type(pub_sha) is not str
            or _DIGEST_RE.fullmatch(pub_sha) is None
            or not 0 < cutoff <= visible <= stamp <= now_ms
            or cutoff < tick_ms
            or now_ms - visible > SUMMARY_MAX_AGE_MS
        ):
            invalid_card_reasons[sym] = "STALE_OR_UNBOUND_RECEIPT"
            continue
        if lane == "GENUINE" and (
            card.get("evidence") != GENUINE
            or receipt.get("source_lane") != GENUINE
            or receipt.get("source_origin") != ORIGIN_GENUINE
        ):
            invalid_card_reasons[sym] = "LANE_PROVENANCE_MISMATCH"
            continue
        if expected_publication_sha256 is not None and pub_sha != expected_publication_sha256:
            raise BridgeError("SUMMARY_MIXED_PUBLICATION")
        publications.add((scan_id, pub_sha))
        evidence_lanes.add(lane)
        as_of_stamps.append(visible)
        valid_cards[sym] = card

    if len(publications) > 1 or len(evidence_lanes) > 1:
        raise BridgeError("SUMMARY_MIXED_PUBLICATION")

    source_scan_id, source_pub_sha = next(iter(publications)) if publications else (None, expected_publication_sha256)
    effective_lane: Literal["GENUINE", "SYNTHETIC"] = (
        next(iter(evidence_lanes))  # type: ignore[assignment]
        if evidence_lanes
        else ("SYNTHETIC" if allow_synthetic else "GENUINE")
    )
    as_of_ms = max(as_of_stamps) if as_of_stamps else None

    horizon_counts, horizon_by_symbol = _parse_horizon_assessment(
        horizon_assessment,
        configured_symbols=universe,
        publication_sha=source_pub_sha,
    )

    rows: list[SummarySymbolRowV1] = []
    struct_counts = {"UP": 0, "DOWN": 0, "RANGE": 0, "TRANSITION": 0, "UNAVAILABLE": 0}
    disp_counts = {
        "EXECUTABLE": 0,
        "WATCH": 0,
        "NO_SETUP": 0,
        "INVALID": 0,
        "SOURCE_BLOCKED": 0,
        "NOT_EVALUATED": 0,
        "MISSING_OR_INVALID": 0,
    }

    for sym in universe:
        sym_error = errors_map.get(sym)
        hz_entry = horizon_by_symbol.get(sym)
        hz_cands = hz_entry.get("candidates", []) if isinstance(hz_entry, Mapping) else None
        hz_count = len(hz_cands) if isinstance(hz_cands, list) else None
        hz_lanes = tuple(
            sorted({c["horizon_lane"] for c in hz_cands if isinstance(c, Mapping) and isinstance(c.get("horizon_lane"), str)})
        ) if isinstance(hz_cands, list) else ()

        if sym not in valid_cards:
            if sym_error:
                disp: SummarySymbolDisposition = "SOURCE_BLOCKED"
                disp_counts["SOURCE_BLOCKED"] += 1
                blocker = str(sym_error)
                note = f"采集/数据源阻断（{sym_error}）"
            elif sym in invalid_card_reasons:
                disp = "INVALID_DATA"
                disp_counts["MISSING_OR_INVALID"] += 1
                blocker = invalid_card_reasons[sym]
                note = f"卡片数据无效或过期（{invalid_card_reasons[sym]}）"
            else:
                disp = "MISSING_DATA"
                disp_counts["MISSING_OR_INVALID"] += 1
                blocker = "SYMBOL_ABSENT_FROM_SCAN"
                note = "本轮扫描缺失该标的"
            struct_counts["UNAVAILABLE"] += 1
            rows.append(
                SummarySymbolRowV1(
                    symbol=sym,
                    disposition=disp,
                    b2_market_status=None,
                    valid_fact=False,
                    card_id=None,
                    latest_price=None,
                    price_source="UNAVAILABLE",
                    change_4h_pct=None,
                    change_4h_available=False,
                    structure_bucket="UNAVAILABLE",
                    structure_label="未提供",
                    dominant_blocker=blocker,
                    funding_rate=None,
                    funding_provenance="UNAVAILABLE",
                    oi_status="UNAVAILABLE",
                    oi_delta_base=None,
                    atr_4h=None,
                    atr_1h=None,
                    atr_unit=None,
                    context_status="UNAVAILABLE",
                    missing_features=("ALL",),
                    horizon_candidate_count=hz_count,
                    horizon_lanes_active=hz_lanes,
                    coverage_note=note,
                    dominant_blocker_zh=translate_summary_reason(blocker),
                    raw_reasons=(blocker,) if blocker else (),
                )
            )
            continue

        card = valid_cards[sym]
        receipt = card["evaluation_receipt"]
        raw_status = card.get("market_status")
        evaluated_flag = card.get("strategy_evaluated") is True
        if raw_status == "SOURCE_BLOCKED":
            disp = "SOURCE_BLOCKED"
            disp_counts["SOURCE_BLOCKED"] += 1
        elif raw_status == "NOT_EVALUATED" or not evaluated_flag:
            disp = "NOT_EVALUATED"
            disp_counts["NOT_EVALUATED"] += 1
        elif raw_status == "EXECUTABLE":
            disp = "EXECUTABLE"
            disp_counts["EXECUTABLE"] += 1
        elif raw_status == "WATCH":
            disp = "WATCH"
            disp_counts["WATCH"] += 1
        elif raw_status == "NO_SETUP":
            disp = "NO_SETUP"
            disp_counts["NO_SETUP"] += 1
        elif raw_status == "INVALID":
            disp = "INVALID"
            disp_counts["INVALID"] += 1
        else:
            disp = "UNSUPPORTED_DATA"
            disp_counts["MISSING_OR_INVALID"] += 1

        # Validate Radar V2 sidecar context if supplied
        ctx_resp_raw = contexts_map.get(sym)
        ctx_resp = None
        ctx_obj = None
        ctx_status = "CONTEXT_ABSENT"
        missing_features: tuple[str, ...] = ("ALL",)
        if ctx_resp_raw is not None:
            try:
                ctx_resp = validate_query_response(
                    ctx_resp_raw, card=dict(card), card_lane=effective_lane, symbols=(sym,),
                )
                ctx_obj = ctx_resp.get("context")
                if isinstance(ctx_obj, Mapping):
                    ctx_status = str(ctx_obj.get("context_status") or "UNKNOWN")
                    feats = ctx_obj.get("features") or {}
                    missing_features = tuple(
                        sorted(k.upper() for k, v in feats.items() if isinstance(v, Mapping) and v.get("status") != "OK")
                    )
                else:
                    ctx_status = str(ctx_resp.get("reason") or "CONTEXT_ABSENT")
            except ContextValidationError:
                ctx_status = "CONTEXT_INVALID"

        struct_bucket, struct_label = _structure_from_context_and_card(card, ctx_obj)
        struct_counts[struct_bucket] += 1

        latest_price, price_source = _extract_price(card)

        # Causal 4H change ONLY if verified bound to exact same publication, bar_cutoff & finalized 4H bar
        change_4h_pct = None
        change_4h_avail = False
        ch_entry = change_map.get(sym)
        if (
            isinstance(ch_entry, Mapping)
            and ch_entry.get("source_publication_sha256") == receipt["source_publication_sha256"]
            and ch_entry.get("bar_cutoff_ms") == receipt["bar_cutoff_venue_ms"]
        ):
            expected_close = (receipt["bar_cutoff_venue_ms"] // SUMMARY_CADENCE_MS) * SUMMARY_CADENCE_MS
            bar_close = ch_entry.get("bar_close_ms")
            if bar_close is None or bar_close == expected_close:
                ratio_dec = _parse_decimal(ch_entry.get("ratio"))
                if ratio_dec is not None:
                    change_4h_pct = _format_signed_pct(ratio_dec)
                    change_4h_avail = True

        # Funding & OI & verified ATR
        ctx_features = ctx_obj.get("features") if isinstance(ctx_obj, Mapping) and isinstance(ctx_obj.get("features"), Mapping) else {}
        funding_rate = None
        funding_prov = "UNAVAILABLE"
        fund_blk = ctx_features.get("funding") if isinstance(ctx_features.get("funding"), Mapping) else None
        if fund_blk and fund_blk.get("status") == "OK":
            f_dec = _parse_decimal((fund_blk.get("values") or {}).get("rate"))
            if f_dec is not None:
                funding_rate = _format_signed_pct(f_dec)
                funding_prov = "RADAR_V2_SETTLED"
        card_ctx = card.get("card_context") if isinstance(card.get("card_context"), Mapping) else {}
        if funding_rate is None:
            mark_vals = (card_ctx.get("mark") or {}).get("values") if isinstance(card_ctx.get("mark"), Mapping) else {}
            if isinstance(mark_vals, Mapping) and mark_vals.get("lastFundingRate") is not None:
                f_dec = _parse_decimal(mark_vals.get("lastFundingRate"))
                if f_dec is not None:
                    funding_rate = _format_signed_pct(f_dec)
                    funding_prov = "CARD_MARK_SNAPSHOT"

        oi_status = "UNAVAILABLE"
        oi_delta = None
        oi_blk = ctx_features.get("oi") if isinstance(ctx_features.get("oi"), Mapping) else None
        if oi_blk:
            oi_status = str(oi_blk.get("status") or "UNAVAILABLE")
            if oi_status == "OK":
                lag5 = (oi_blk.get("values") or {}).get("lag5") or {}
                if lag5.get("status") == "OK" and lag5.get("delta_base") is not None:
                    oi_delta = f"{lag5['delta_base']} {lag5.get('base_asset', '')}".strip()

        atr_4h_info = extract_verified_atr(ctx_resp, frame="4h")
        atr_1h_info = extract_verified_atr(ctx_resp, frame="1h")
        atr_4h_val = atr_4h_info["value"] if atr_4h_info is not None else None
        atr_1h_val = atr_1h_info["value"] if atr_1h_info is not None else None
        atr_unit = (atr_4h_info or atr_1h_info or {}).get("unit")

        blocker = _dominant_blocker(card, disp, sym_error)
        raw_reasons = tuple(str(r).strip() for r in (card.get("reasons") or ()) if isinstance(r, str) and r.strip())
        if sym_error and str(sym_error) not in raw_reasons:
            raw_reasons = (str(sym_error), *raw_reasons)
        plan_blk = card.get("plan") if isinstance(card.get("plan"), Mapping) else {}
        spread = _exact_decimal_str(plan_blk.get("spread_usdt"))
        liquidity_source, oi_provenance = "UNAVAILABLE", "UNAVAILABLE"
        oi_base = None
        if disp == "NO_SETUP" and card.get("plan") is None:
            quote = card_ctx.get("quote")
            quote_vals = quote.get("values") if isinstance(quote, Mapping) else None
            if isinstance(quote_vals, Mapping):
                spread = _observed_quote_spread(quote_vals)
                if spread is not None:
                    liquidity_source = OBSERVED_QUOTE_SOURCE
            oi_base = _observed_open_interest(card_ctx)
            if oi_base is not None:
                oi_provenance = EXCHANGE_OI_PROVENANCE

        ep_blk = card.get("episode") if isinstance(card.get("episode"), Mapping) else {}
        raw_dir = plan_blk.get("direction") or ep_blk.get("direction")
        direction = raw_dir if raw_dir in ("LONG", "SHORT") else None
        watch_prox = _exact_decimal_str(card.get("watch_proximity_usdt"))
        if disp == "NO_SETUP" and horizon_counts.coverage_status != "MULTI_HORIZON_COMPLETE":
            cov_note = "B2 无形态（多周期覆盖不完整）"
        elif disp == "NO_SETUP":
            cov_note = f"B2 无形态 · 多周期候选 {hz_count or 0} 条"
        elif hz_count is not None:
            cov_note = f"B2 {disp} · 多周期候选 {hz_count} 条"
        else:
            cov_note = f"B2 {disp}（多周期未覆盖）"

        rows.append(
            SummarySymbolRowV1(
                symbol=sym,
                disposition=disp,
                b2_market_status=str(raw_status) if isinstance(raw_status, str) else None,
                valid_fact=True,
                card_id=str(card.get("card_id")) if isinstance(card.get("card_id"), str) else None,
                latest_price=latest_price,
                price_source=price_source,
                change_4h_pct=change_4h_pct,
                change_4h_available=change_4h_avail,
                structure_bucket=struct_bucket,
                structure_label=struct_label,
                dominant_blocker=blocker,
                funding_rate=funding_rate,
                funding_provenance=funding_prov,
                oi_status=oi_status,
                oi_delta_base=oi_delta,
                atr_4h=atr_4h_val,
                atr_1h=atr_1h_val,
                atr_unit=atr_unit,
                context_status=ctx_status,
                missing_features=missing_features,
                horizon_candidate_count=hz_count,
                horizon_lanes_active=hz_lanes,
                coverage_note=cov_note,
                dominant_blocker_zh=translate_summary_reason(blocker),
                raw_reasons=raw_reasons,
                direction=direction,
                watch_proximity_usdt=watch_prox,
                spread_usdt=spread,
                liquidity_source=liquidity_source,
                oi_base=oi_base,
                oi_provenance=oi_provenance,
                daily_tone=(card.get("features_view", {}).get("background_1d") or {}).get("tone")
                if isinstance(card.get("features_view"), Mapping)
                and isinstance(card["features_view"].get("background_1d"), Mapping) else None,
                observed_oi_base=_observed_open_interest(card_ctx),
                observed_spread_usdt=_observed_quote_spread((card_ctx.get("quote") or {}).get("values") or {})
                if isinstance(card_ctx.get("quote"), Mapping) else None,
            )
        )

    valid_count = len(valid_cards)
    if valid_count == 0:
        coverage_status: SummaryCoverageStatus = "ZERO_VALID_FACTS"
    elif valid_count == len(universe):
        coverage_status = "COMPLETE"
    else:
        coverage_status = "PARTIAL"

    deliverable_ready = valid_count >= 1 and source_pub_sha is not None and _DIGEST_RE.fullmatch(source_pub_sha) is not None
    universe_digest = digest(list(universe))
    summary_id = digest([
        "QUANT_MARKET_SUMMARY_V4",
        tick_ms,
        source_pub_sha or "NO_PUBLICATION",
        list(universe),
        config_sha256 or "NO_CONFIG",
    ])

    dist = MarketStructureDistributionV1(
        up_symbols=struct_counts["UP"],
        down_symbols=struct_counts["DOWN"],
        range_symbols=struct_counts["RANGE"],
        transition_symbols=struct_counts["TRANSITION"],
        unavailable_symbols=struct_counts["UNAVAILABLE"],
    )

    # Concise deterministic summary (informative synthesis, never just repeating KPI counts)
    def _short_sym(s: str) -> str:
        return s[:-4] if s.endswith("USDT") and len(s) > 4 else s

    exec_syms = [_short_sym(r.symbol) for r in rows if r.disposition == "EXECUTABLE"]
    watch_rows = [r for r in rows if r.disposition == "WATCH"]
    abnormal_syms = [
        _short_sym(r.symbol) for r in rows
        if r.disposition in ("INVALID", "SOURCE_BLOCKED", "NOT_EVALUATED", "MISSING_DATA", "INVALID_DATA", "UNSUPPORTED_DATA")
    ]
    mh_total = (
        (horizon_counts.intraday_candidates or 0)
        + (horizon_counts.swing_short_candidates or 0)
        + (horizon_counts.swing_medium_candidates or 0)
    )
    if horizon_counts.coverage_status == "MULTI_HORIZON_COMPLETE":
        scope_tail = f"多周期完整评估（共 {mh_total} 条候选）"
    elif horizon_counts.coverage_status == "MULTI_HORIZON_PARTIAL":
        scope_tail = f"多周期部分覆盖（{len(horizon_counts.evaluated_symbols)}/{len(universe)}）"
    else:
        scope_tail = "当前仅基础 B2 评估"

    if coverage_status == "ZERO_VALID_FACTS":
        det_summary = (
            f"本 4H 窗口覆盖 {len(universe)} 个配置标的，但有效事实为 0（已阻止实盘发送），请核查采集与发布状态。"
        )
    elif exec_syms or watch_rows:
        parts = [f"市场{dist.bias_label}"]
        if exec_syms:
            parts.append(f"{'、'.join(exec_syms)} 达行情侧可执行条件")
        if watch_rows:
            watch_desc = "、".join(
                f"{_short_sym(r.symbol)}（{r.dominant_blocker_zh or '待触发确认'}）"
                for r in watch_rows[:2]
            )
            if len(watch_rows) > 2:
                watch_desc += f" 等 {len(watch_rows)} 标的"
            parts.append(f"重点关注 {watch_desc}")
        if abnormal_syms:
            parts.append(f"异常/待核查：{'、'.join(abnormal_syms)}")
        parts.append(scope_tail)
        det_summary = "；".join(parts) + "。"
    elif coverage_status == "COMPLETE" and not abnormal_syms:
        det_summary = f"市场{dist.bias_label}，全部标的暂无有效 B2 入场形态，保持观望；{scope_tail}。"
    else:
        abn_frag = f"{'、'.join(abnormal_syms)} 数据异常或未评估" if abnormal_syms else "部分标的覆盖不完整"
        det_summary = f"市场{dist.bias_label}，{abn_frag}，其余有效标的暂无形态；{scope_tail}。"

    return MarketSummaryViewV1(
        summary_id=summary_id,
        universe_digest=universe_digest,
        tick_ms=tick_ms,
        now_ms=now_ms,
        as_of_ms=as_of_ms,
        source_scan_id=source_scan_id,
        source_publication_sha256=source_pub_sha,
        config_sha256=config_sha256,
        evidence_lane=effective_lane,
        configured_symbols=universe,
        coverage_status=coverage_status,
        valid_fact_count=valid_count,
        deliverable_publication_ready=deliverable_ready,
        executable_count=disp_counts["EXECUTABLE"],
        watch_count=disp_counts["WATCH"],
        no_setup_count=disp_counts["NO_SETUP"],
        invalid_count=disp_counts["INVALID"],
        source_blocked_count=disp_counts["SOURCE_BLOCKED"],
        not_evaluated_count=disp_counts["NOT_EVALUATED"],
        missing_or_invalid_count=disp_counts["MISSING_OR_INVALID"],
        structure_distribution=dist,
        horizon_counts=horizon_counts,
        rows=tuple(rows),
        deterministic_summary=det_summary,
    )
