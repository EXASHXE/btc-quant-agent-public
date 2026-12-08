"""Multi-timeframe + Regime Visual Foundation over Frozen B2 causal snapshots (CLIENT-10).

Strictly read-only visualization of existing Frozen B2 published facts (Card A +
validated MarketContextV1). Zero extra market requests, zero lookahead, zero new
indicators, zero renderer-side strategy qualification. S9 remains DEFAULT_OFF and
shadow families are non-eligible.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import native_card_ui as ui
from . import v6_visual_ui as v6
from .client05_cards import (
    B2_STRATEGY,
    HARD_BREAK,
    SIMULATION,
    STATES,
    _actions,
    _bounded_card,
    _button,
    _fingerprint,
    _metric,
    _price,
    _t,
    _time,
)
from .facade import BridgeError, card_evidence, positive_timestamp, source_as_of
from .feishu_card import DAILY, REGIME, SIGNAL, STRUCTURE
from .unified_opportunity_view import _observed_quote_spread

MTF_VIEW_SCHEMA = "QUANT_MTF_REGIME_VIEW_V1"
DEFAULT_MAX_SNAPSHOT_AGE_MS = 240_000  # 4 minutes (matches Radar V2 freshness)
DEFAULT_MAX_QUOTE_AGE_MS = 60_000

# 24/7 continuous crypto market bar widths and publication lag tolerances.
# A closed bar of width W is fresh iff 0 <= (now_ms - closed_bar_end_ms) <= W + lag_tolerance_ms.
TIMEFRAME_WIDTH_MS: dict[str, int] = {
    "1D": 86_400_000,   # 24 hours
    "4H": 14_400_000,   # 4 hours
    "1H": 3_600_000,    # 1 hour
    "15m": 900_000,     # 15 minutes
    "5m": 300_000,      # 5 minutes
}
TIMEFRAME_LAG_TOLERANCE_MS: dict[str, int] = {
    "1D": 300_000,      # 5 minutes publication grace after UTC 00:00 daily close
    "4H": 240_000,      # 4 minutes publication grace (matches Radar V2)
    "1H": 240_000,      # 4 minutes publication grace
    "15m": 240_000,     # 4 minutes publication grace
    "5m": 240_000,      # 4 minutes publication grace
}

ALIGNMENT_LABELS = {
    "ALIGNED": ("gain", "EMA背景与4H一致"),
    "CONFLICT": ("warn", "结构冲突（仅说明，非新信号）"),
    "PARTIAL": ("warn", "部分对齐 / 待补齐"),
    "UNKNOWN": ("secondary", "结构未知"),
}
BAR_STATE_LABELS = {
    "CLOSED_CONFIRMED": ("gain", "已收盘确认"),
    "CLOSED": ("primary", "已收盘"),
    "PENDING_CLOSE": ("warn", "待收盘确认（形成中不触发）"),
    "FORMING_UNCONFIRMED": ("warn", "形成中 · 未确认"),
    "STALE": ("warn", "数据过期"),
    "COMBINED_ONLY": ("secondary", "仅组合口径（未拆分）"),
    "UNKNOWN": ("warn", "时效未知（缺少收盘时间戳）"),
    "UNAVAILABLE": ("secondary", "缺失 / 不可用"),
}


def timeframe_max_age_ms(frame: str, *, lag_tolerance_ms: int | None = None) -> int:
    """Return maximum allowed age (ms) for a closed bar of the given timeframe."""
    if frame not in TIMEFRAME_WIDTH_MS:
        raise BridgeError("MTF_TIMEFRAME_INVALID")
    tol = TIMEFRAME_LAG_TOLERANCE_MS[frame] if lag_tolerance_ms is None else lag_tolerance_ms
    return TIMEFRAME_WIDTH_MS[frame] + tol


def evaluate_timeframe_freshness(
    frame: str,
    closed_bar_end_ms: int | None,
    *,
    now_ms: int,
    lag_tolerance_ms: int | None = None,
) -> tuple[str, int | None, int]:
    """Evaluate closed-bar freshness strictly from its own watermark/end timestamp.

    Returns (freshness, age_ms, max_age_ms) where freshness is one of:
    FRESH | STALE | MISSING | FUTURE.
    """
    max_age = timeframe_max_age_ms(frame, lag_tolerance_ms=lag_tolerance_ms)
    if not positive_timestamp(closed_bar_end_ms):
        return "MISSING", None, max_age
    age = now_ms - closed_bar_end_ms
    if age < 0:
        return "FUTURE", age, max_age
    if age > max_age:
        return "STALE", age, max_age
    return "FRESH", age, max_age


def evaluate_quote_freshness(
    quote_ts_ms: int | None,
    *,
    now_ms: int,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    has_quote_values: bool = False,
) -> tuple[str, int | None]:
    """Evaluate quote freshness strictly from explicit quote timestamps (never card as_of_ms)."""
    if quote_ts_ms is None:
        return ("UNKNOWN" if has_quote_values else "UNAVAILABLE"), None
    if not positive_timestamp(quote_ts_ms):
        return "UNKNOWN", None
    age = now_ms - quote_ts_ms
    if age < 0:
        return "FUTURE", age
    if age > max_quote_age_ms:
        return "STALE", age
    return "FRESH", age


def _resolve_bar_state(nominal: str, *, layer_freshness: str, card_is_stale: bool) -> str:
    """Map nominal bar state and per-layer freshness without masking stale/missing/future bars."""
    if layer_freshness == "MISSING":
        if nominal == "COMBINED_ONLY":
            return "STALE" if card_is_stale else "COMBINED_ONLY"
        return "UNKNOWN"
    if layer_freshness in ("STALE", "FUTURE"):
        return "STALE"
    if card_is_stale:
        return "STALE"
    return nominal


@dataclass(frozen=True, slots=True)
class TimeframeLayerState:
    frame: str  # "1D", "4H", "1H", "15m", "5m/Quote"
    bar_state: str  # CLOSED_CONFIRMED | CLOSED | PENDING_CLOSE | FORMING_UNCONFIRMED | STALE | COMBINED_ONLY | UNKNOWN | UNAVAILABLE
    direction: str | None  # UP | DOWN | RANGE | TRANSITION | LONG | SHORT | None
    headline: str
    detail: str
    closed_bar_end_ms: int | None
    source_field: str
    freshness: str = "UNAVAILABLE"  # FRESH | STALE | MISSING | FUTURE | UNAVAILABLE
    age_ms: int | None = None
    max_age_ms: int | None = None
    background_bias: str | None = None  # ABOVE_EMA | AT_OR_BELOW_EMA | None
    quote_ts_ms: int | None = None
    quote_freshness: str | None = None  # FRESH | STALE | UNKNOWN | FUTURE | UNAVAILABLE | None


@dataclass(frozen=True, slots=True)
class MtfRegimeViewV1:
    schema: str
    symbol: str
    card_id: str | None
    market_status: str
    plan_direction: str | None
    strategy_id: str
    s9_status: str  # always "DEFAULT_OFF"
    shadow_families_actionable: bool  # always False
    shadow_families_observed: tuple[str, ...]
    evidence_lane: str
    bar_cutoff_ms: int | None
    as_of_ms: int | None
    age_ms: int | None
    is_stale: bool
    source_publication_sha256: str | None
    context_source_sha: str | None
    source_digest_mismatch: bool
    mismatch_reasons: tuple[str, ...]
    combined_regime_string: str | None
    alignment_state: str  # ALIGNED | CONFLICT | PARTIAL | UNKNOWN
    alignment_note: str
    layers: tuple[TimeframeLayerState, ...]


def _extract_context_dict(market_context) -> dict | None:
    if market_context is None or type(market_context) is not dict:
        return None
    if market_context.get("schema") == "S6_CONTEXT_QUERY_V1":
        ctx = market_context.get("context")
        return ctx if type(ctx) is dict else None
    if market_context.get("schema_version") == "QUANT_MARKET_CONTEXT_V1":
        return market_context
    return None


def _dir_icon_name(direction: str | None) -> str | None:
    if direction in ("UP", "LONG"):
        return "long"
    if direction in ("DOWN", "SHORT"):
        return "short"
    return None


def build_mtf_regime_view(
    card: dict,
    *,
    market_context: dict | None = None,
    now_ms: int,
    shadow_families: tuple[str, ...] = (),
    max_snapshot_age_ms: int = DEFAULT_MAX_SNAPSHOT_AGE_MS,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
) -> MtfRegimeViewV1:
    """Project Frozen B2 published snapshot facts into a 5-layer causal MTF view.

    Never infers separate 1D/4H components if only a combined regime string exists,
    never performs renderer-side strategy qualification, and never makes S9 or shadow
    families actionable.
    """
    if type(card) is not dict or not isinstance(card.get("symbol"), str):
        raise BridgeError("MTF_CARD_INVALID")
    if not positive_timestamp(now_ms):
        raise BridgeError("MTF_CLOCK_INVALID")

    symbol = card["symbol"]
    market_status = card.get("market_status") or "NOT_EVALUATED"
    evidence_lane = card_evidence(card)
    receipt = card.get("evaluation_receipt") or {}
    bar_cutoff_ms = receipt.get("bar_cutoff_venue_ms") if positive_timestamp(receipt.get("bar_cutoff_venue_ms")) else None
    as_of_ms = source_as_of(card)
    age_ms = (now_ms - as_of_ms) if as_of_ms is not None else None
    is_stale = age_ms is None or age_ms < 0 or age_ms > max_snapshot_age_ms
    pub_sha = receipt.get("source_publication_sha256") if isinstance(receipt.get("source_publication_sha256"), str) else None

    ctx = _extract_context_dict(market_context)
    ctx_source_sha = ctx.get("source_sha") if ctx else None
    mismatch_reasons: list[str] = []
    if ctx is not None:
        if ctx.get("symbol") != symbol:
            mismatch_reasons.append("CONTEXT_SYMBOL_MISMATCH")
        if as_of_ms is not None and ctx.get("as_of_ms") != as_of_ms:
            mismatch_reasons.append("CONTEXT_AS_OF_MISMATCH")
        if isinstance(market_context, dict) and market_context.get("card_id") not in (None, card.get("card_id")):
            mismatch_reasons.append("CONTEXT_CARD_ID_MISMATCH")
        expected_ctx_sha = receipt.get("context_source_sha")
        if expected_ctx_sha and ctx_source_sha and expected_ctx_sha != ctx_source_sha:
            mismatch_reasons.append("SOURCE_DIGEST_MISMATCH")
    episode = card.get("episode") or {}
    if (episode.get("freeze_source_publication_sha256") and pub_sha
            and card.get("episode_state") == "INVALID"
            and episode["freeze_source_publication_sha256"] != pub_sha):
        # Historical freeze digest may differ legitimately across ticks, but explicit
        # card_context publication_sha mismatch is a hard digest conflict.
        pass
    card_ctx_pub = (card.get("card_context") or {}).get("source_publication_sha256")
    if card_ctx_pub and pub_sha and card_ctx_pub != pub_sha:
        mismatch_reasons.append("SOURCE_DIGEST_MISMATCH")

    source_digest_mismatch = bool(mismatch_reasons)
    # Do not trust mismatched context features!
    safe_ctx = None if source_digest_mismatch else ctx
    completeness = (safe_ctx or {}).get("candle_completeness") or {}

    features_view = card.get("features_view") or {}
    bg_1d = features_view.get("background_1d") if isinstance(features_view.get("background_1d"), dict) else None
    reg_4h = (
        card.get("current_regime_4h")
        if isinstance(card.get("current_regime_4h"), dict)
        else (features_view.get("regime_4h") if isinstance(features_view.get("regime_4h"), dict) else None)
    )
    sig_1h = features_view.get("signal_1h") if isinstance(features_view.get("signal_1h"), dict) else None
    screen = features_view.get("screen") or episode.get("family")
    plan = card.get("plan") or {}
    plan_direction = plan.get("direction") or episode.get("direction")
    reasons = tuple(card.get("reasons") or ())

    # Combined regime string from MarketContext (if available)
    combined_regime = None
    if safe_ctx is not None:
        reg_blk = (safe_ctx.get("features") or {}).get("regime") or {}
        if reg_blk.get("status") == "OK" and isinstance(reg_blk.get("values"), dict):
            combined_regime = reg_blk["values"].get("regime_1d_4h")

    # --- Layer 1: 1D EMA Background Bias (never overstated as directional regime) ---
    d1_tone: str | None = None
    d1_published_regime: str | None = None
    if bg_1d and bg_1d.get("tone") in DAILY:
        d1_tone = bg_1d["tone"]
        if bg_1d.get("regime_state") in ("UP", "DOWN", "RANGE", "TRANSITION"):
            d1_published_regime = bg_1d["regime_state"]
        raw_d1_end = bg_1d["latest_end_ms"] if "latest_end_ms" in bg_1d else (completeness.get("1d") or {}).get("watermark_ms")
        d1_end = raw_d1_end if positive_timestamp(raw_d1_end) else None
        d1_fresh, d1_age, d1_max_age = evaluate_timeframe_freshness("1D", d1_end, now_ms=now_ms)
        d1_bar_state = _resolve_bar_state("CLOSED", layer_freshness=d1_fresh, card_is_stale=is_stale)
        close_txt = _price(bg_1d.get("close"))
        ema_txt = _price(bg_1d.get("ema10"))
        detail_parts = [
            f"1D 收盘 {close_txt}" if close_txt else None,
            f"EMA10 {ema_txt}" if ema_txt else None,
            "仅日线 EMA 背景偏向（非独立 1D 趋势体制）" if d1_published_regime is None else None,
            "1D 收盘时间戳晚于当前时间（时钟异常）" if d1_fresh == "FUTURE" else None,
            "缺少 1D 收盘时间戳" if d1_fresh == "MISSING" else None,
        ]
        layer_1d = TimeframeLayerState(
            frame="1D",
            bar_state=d1_bar_state,
            direction=d1_published_regime,
            headline=f"EMA10 背景 · {DAILY[d1_tone]}",
            detail=" · ".join(filter(None, detail_parts)) or "已发布日线 EMA 背景",
            closed_bar_end_ms=d1_end,
            source_field="features_view.background_1d",
            freshness=d1_fresh,
            age_ms=d1_age,
            max_age_ms=d1_max_age,
            background_bias=d1_tone,
        )
    elif combined_regime:
        # Strict contract: NEVER invent separate 1D EMA/components when only a combined string exists!
        raw_d1_wm = (completeness.get("1d") or {}).get("watermark_ms")
        d1_wm = raw_d1_wm if positive_timestamp(raw_d1_wm) else None
        d1_fresh, d1_age, d1_max_age = evaluate_timeframe_freshness("1D", d1_wm, now_ms=now_ms)
        layer_1d = TimeframeLayerState(
            frame="1D",
            bar_state=_resolve_bar_state("COMBINED_ONLY", layer_freshness=d1_fresh, card_is_stale=is_stale),
            direction=None,
            headline=f"组合口径 {combined_regime}",
            detail="仅存在 1D|4H 组合标签，未推断独立 1D 分项",
            closed_bar_end_ms=d1_wm,
            source_field="market_context.features.regime.regime_1d_4h",
            freshness=d1_fresh,
            age_ms=d1_age,
            max_age_ms=d1_max_age,
        )
    else:
        layer_1d = TimeframeLayerState(
            frame="1D",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="1D 结构缺失",
            detail="当前快照未包含 1D 背景字段",
            closed_bar_end_ms=None,
            source_field="ABSENT",
            freshness="UNAVAILABLE",
            max_age_ms=timeframe_max_age_ms("1D"),
        )

    # --- Layer 2: 4H Current Regime & Structure ---
    h4_dir: str | None = None
    if reg_4h and reg_4h.get("state") in ("UP", "DOWN", "RANGE", "TRANSITION"):
        h4_state = reg_4h["state"]
        h4_dir = h4_state
        h4_struct = STRUCTURE.get(reg_4h.get("structure"))
        raw_h4_end = reg_4h["latest_end_ms"] if "latest_end_ms" in reg_4h else (completeness.get("4h") or {}).get("watermark_ms")
        h4_end = raw_h4_end if positive_timestamp(raw_h4_end) else None
        h4_fresh, h4_age, h4_max_age = evaluate_timeframe_freshness("4H", h4_end, now_ms=now_ms)
        h4_detail_parts = [
            h4_struct or "4H 摆动结构未标注",
            "4H 收盘时间戳晚于当前时间（时钟异常）" if h4_fresh == "FUTURE" else None,
            "缺少 4H 收盘时间戳" if h4_fresh == "MISSING" else None,
        ]
        layer_4h = TimeframeLayerState(
            frame="4H",
            bar_state=_resolve_bar_state("CLOSED", layer_freshness=h4_fresh, card_is_stale=is_stale),
            direction=h4_dir,
            headline=REGIME.get(h4_state, h4_state),
            detail=" · ".join(filter(None, h4_detail_parts)),
            closed_bar_end_ms=h4_end,
            source_field="current_regime_4h",
            freshness=h4_fresh,
            age_ms=h4_age,
            max_age_ms=h4_max_age,
        )
    elif combined_regime:
        raw_h4_wm = (completeness.get("4h") or {}).get("watermark_ms")
        h4_wm = raw_h4_wm if positive_timestamp(raw_h4_wm) else None
        h4_fresh, h4_age, h4_max_age = evaluate_timeframe_freshness("4H", h4_wm, now_ms=now_ms)
        layer_4h = TimeframeLayerState(
            frame="4H",
            bar_state=_resolve_bar_state("COMBINED_ONLY", layer_freshness=h4_fresh, card_is_stale=is_stale),
            direction=None,
            headline=f"组合口径 {combined_regime}",
            detail="仅存在 1D|4H 组合标签，未推断独立 4H 分项",
            closed_bar_end_ms=h4_wm,
            source_field="market_context.features.regime.regime_1d_4h",
            freshness=h4_fresh,
            age_ms=h4_age,
            max_age_ms=h4_max_age,
        )
    else:
        layer_4h = TimeframeLayerState(
            frame="4H",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="4H 结构缺失",
            detail="当前快照未包含 4H 方向或结构字段",
            closed_bar_end_ms=None,
            source_field="ABSENT",
            freshness="UNAVAILABLE",
            max_age_ms=timeframe_max_age_ms("4H"),
        )

    # --- Layer 3: 1H Setup / Pullback / Early Continuation ---
    raw_h1_end = (
        sig_1h["bar_end_ms"]
        if sig_1h and "bar_end_ms" in sig_1h
        else (completeness.get("1h") or {}).get("watermark_ms")
    )
    h1_end = raw_h1_end if positive_timestamp(raw_h1_end) else None
    h1_fresh, h1_age, h1_max_age = evaluate_timeframe_freshness("1H", h1_end, now_ms=now_ms)
    if screen:
        family = episode.get("family")
        headline = SIGNAL.get(family or screen) or SIGNAL.get(screen) or str(screen)
        details_1h = []
        if family and family in SIGNAL:
            details_1h.append(f"形态 {SIGNAL[family]}")
        if sig_1h and sig_1h.get("matching_families"):
            details_1h.append("匹配 " + "/".join(str(f) for f in sig_1h["matching_families"]))
        if "ONE_HOUR_TREND_NOT_ALIGNED" in reasons:
            details_1h.append("1H 尚未与 4H 对齐")
        elif "REGIME_NOT_DIRECTIONAL" in reasons:
            details_1h.append("待 4H 确立方向")
        if h1_fresh == "FUTURE":
            details_1h.append("1H 收盘时间戳晚于当前时间（时钟异常）")
        elif h1_fresh == "MISSING":
            details_1h.append("缺少 1H 收盘时间戳")
        layer_1h = TimeframeLayerState(
            frame="1H",
            bar_state=_resolve_bar_state("CLOSED", layer_freshness=h1_fresh, card_is_stale=is_stale),
            direction=plan_direction if family else None,
            headline=headline,
            detail=" · ".join(details_1h) or "基于已收盘 1H K线筛选",
            closed_bar_end_ms=h1_end,
            source_field="features_view.screen",
            freshness=h1_fresh,
            age_ms=h1_age,
            max_age_ms=h1_max_age,
        )
    else:
        layer_1h = TimeframeLayerState(
            frame="1H",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="1H 筛选状态缺失",
            detail="未发布 1H 形态字段",
            closed_bar_end_ms=h1_end,
            source_field="ABSENT",
            freshness="UNAVAILABLE",
            age_ms=h1_age,
            max_age_ms=h1_max_age,
        )

    # --- Layer 4: 15m Confirmed-Close Trigger / Pending Confirmation ---
    trigger_bar = episode.get("trigger_bar") or card.get("trigger_bar")
    if isinstance(trigger_bar, dict) and "end_ms" in trigger_bar:
        raw_m15_end = trigger_bar["end_ms"]
    else:
        raw_m15_end = (completeness.get("15m") or {}).get("watermark_ms")
    m15_end = raw_m15_end if positive_timestamp(raw_m15_end) else None
    m15_fresh, m15_age, m15_max_age = evaluate_timeframe_freshness("15m", m15_end, now_ms=now_ms)
    ep_state = card.get("episode_state")
    conf_line = _price(episode.get("confirmation_line"))
    m15_anom = (
        " · 15m 收盘时间戳晚于当前时间（时钟异常）" if m15_fresh == "FUTURE"
        else (" · 缺少 15m 收盘时间戳" if m15_fresh == "MISSING" else "")
    )

    if ep_state == "TRIGGERED" or "INDEPENDENT_15M_CONFIRMED" in reasons or market_status == "EXECUTABLE":
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state=_resolve_bar_state("CLOSED_CONFIRMED", layer_freshness=m15_fresh, card_is_stale=is_stale),
            direction=plan_direction,
            headline="15m 已收盘确认触发",
            detail=(f"确认线 {conf_line} USDT · 独立收盘成立" if conf_line else "独立 15m 已收盘确认") + m15_anom,
            closed_bar_end_ms=m15_end,
            source_field="episode_state/reasons",
            freshness=m15_fresh,
            age_ms=m15_age,
            max_age_ms=m15_max_age,
        )
    elif (ep_state == "CANDIDATE" or market_status == "WATCH"
          or "INDEPENDENT_15M_PENDING" in reasons
          or "WICK_ONLY_BREAKOUT" in reasons
          or "TRIGGER_BODY_NOT_CONFIRMED" in reasons):
        pending_note = (
            "影线刺破未收盘确认（形成中不触发）" if "WICK_ONLY_BREAKOUT" in reasons
            else ("实体未达标，待下一根 15m 收盘" if "TRIGGER_BODY_NOT_CONFIRMED" in reasons
                  else "等待 15m 已收盘突破确认")
        )
        detail_15m = (f"确认线 {conf_line} USDT · {pending_note}" if conf_line else pending_note) + m15_anom
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state=_resolve_bar_state("PENDING_CLOSE", layer_freshness=m15_fresh, card_is_stale=is_stale),
            direction=plan_direction,
            headline="15m 待收盘确认",
            detail=detail_15m,
            closed_bar_end_ms=m15_end,
            source_field="episode_state/confirmation_line",
            freshness=m15_fresh,
            age_ms=m15_age,
            max_age_ms=m15_max_age,
        )
    elif ep_state == "INVALID" or market_status == "INVALID":
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state=_resolve_bar_state("CLOSED", layer_freshness=m15_fresh, card_is_stale=is_stale),
            direction=None,
            headline="15m 触发已失效",
            detail="结构或条件失效，不再触发" + m15_anom,
            closed_bar_end_ms=m15_end,
            source_field="episode_state",
            freshness=m15_fresh,
            age_ms=m15_age,
            max_age_ms=m15_max_age,
        )
    else:
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="无 15m 触发计划",
            detail="当前无活跃候选触发线",
            closed_bar_end_ms=m15_end,
            source_field="ABSENT",
            freshness="UNAVAILABLE",
            age_ms=m15_age,
            max_age_ms=m15_max_age,
        )

    # --- Layer 5: 5m Candle Watermark & Quote Actionability (strictly separated) ---
    raw_m5_end = (completeness.get("5m") or {}).get("watermark_ms")
    m5_end = raw_m5_end if positive_timestamp(raw_m5_end) else None
    m5_fresh, m5_age, m5_max_age = evaluate_timeframe_freshness("5m", m5_end, now_ms=now_ms)
    card_ctx = card.get("card_context") or {}
    quote_obs = card_ctx.get("quote") or {}
    quote_vals = quote_obs.get("values") if isinstance(quote_obs.get("values"), dict) else {}
    # Strictly derive quote timestamp from quote_obs ONLY — NEVER fall back to card as_of_ms!
    raw_q_event = quote_obs.get("event_ms")
    raw_q_avail = quote_obs.get("available_ms")
    quote_ts = (
        raw_q_event if positive_timestamp(raw_q_event)
        else (raw_q_avail if positive_timestamp(raw_q_avail) else None)
    )
    spread = _observed_quote_spread(quote_vals)
    bid = _price(quote_vals.get("bidPrice"))
    ask = _price(quote_vals.get("askPrice"))
    has_quote_vals = bool(spread is not None or (bid and ask))
    q_fresh, _ = evaluate_quote_freshness(
        quote_ts, now_ms=now_ms, max_quote_age_ms=max_quote_age_ms, has_quote_values=has_quote_vals,
    )
    has_5m_or_quote = bool(has_quote_vals or m5_end is not None or quote_ts is not None)

    if not has_5m_or_quote:
        layer_5m = TimeframeLayerState(
            frame="5m/Quote",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="5m 与盘口快照缺失",
            detail="当前快照未提供买卖一价差或 5m 水位",
            closed_bar_end_ms=None,
            source_field="ABSENT",
            freshness="UNAVAILABLE",
            max_age_ms=m5_max_age,
            quote_ts_ms=None,
            quote_freshness="UNAVAILABLE",
        )
    else:
        if is_stale or m5_fresh in ("STALE", "FUTURE") or q_fresh in ("STALE", "FUTURE"):
            state_5m = "STALE"
        elif m5_fresh == "FRESH":
            state_5m = "CLOSED"
        else:
            # Missing 5m watermark NEVER becomes CLOSED, even if quote values/timestamps exist.
            state_5m = "UNKNOWN"

        if state_5m == "STALE":
            if m5_fresh in ("STALE", "FUTURE") and q_fresh in ("STALE", "FUTURE"):
                headline_5m = "5m 与盘口均已过期/异常"
            elif m5_fresh in ("STALE", "FUTURE"):
                headline_5m = "5m 水位已过期/异常"
            elif q_fresh in ("STALE", "FUTURE"):
                headline_5m = "5m 有效 · 盘口已过期/异常" if m5_fresh == "FRESH" else "盘口已过期/异常"
            else:
                headline_5m = "快照已过期（5m/盘口）"
        elif state_5m == "UNKNOWN":
            headline_5m = "5m 水位缺失 · 时效未确认"
        elif q_fresh == "UNKNOWN":
            headline_5m = "5m 已收盘 · 盘口时间未知"
        elif q_fresh == "UNAVAILABLE":
            headline_5m = "5m 已收盘 · 盘口缺失"
        else:
            headline_5m = "5m 与盘口可执行参考"

        bits_5m = []
        if bid and ask:
            bits_5m.append(f"买一 {bid} / 卖一 {ask}")
        if spread is not None:
            bits_5m.append(f"价差 {_metric(spread)} USDT")
        if q_fresh == "FRESH" and quote_ts is not None:
            bits_5m.append(f"盘口时间 {_time(quote_ts)}")
        elif q_fresh == "STALE" and quote_ts is not None:
            bits_5m.append(f"盘口已过期 ({_time(quote_ts)})")
        elif q_fresh == "FUTURE":
            bits_5m.append("盘口时间戳晚于当前时间（时钟异常）")
        elif q_fresh == "UNKNOWN":
            bits_5m.append("盘口时间 UNKNOWN/UNAVAILABLE（不以卡片发布时间替代）")
        else:
            bits_5m.append("盘口 UNAVAILABLE")
        if m5_fresh == "FUTURE":
            bits_5m.append("5m 水位晚于当前时间（时钟异常）")
        elif m5_fresh == "MISSING":
            bits_5m.append("5m 收盘水位缺失")
        if "ADVERSE_5M_MOMENTUM" in reasons:
            bits_5m.append("5m 动能逆向")
        if "OUTSIDE_ENTRY_ZONE" in reasons:
            bits_5m.append("现价偏离入场区")
        if "REFERENCE_LIQUIDITY_INSUFFICIENT" in reasons:
            bits_5m.append("参考流动性不足")

        layer_5m = TimeframeLayerState(
            frame="5m/Quote",
            bar_state=state_5m,
            direction=None,
            headline=headline_5m,
            detail=" · ".join(bits_5m) or "已收盘 5m 水位有效",
            closed_bar_end_ms=m5_end,
            source_field="card_context.quote/candle_completeness.5m",
            freshness=m5_fresh,
            age_ms=m5_age,
            max_age_ms=m5_max_age,
            quote_ts_ms=quote_ts,
            quote_freshness=q_fresh,
        )

    # --- Alignment / Conflict / Unknown strictly from published facts ---
    # Compares 1D EMA10 background bias with 4H regime without claiming two confirmed trend directions.
    if source_digest_mismatch:
        alignment_state = "UNKNOWN"
        alignment_note = "源摘要不一致（SOURCE_DIGEST_MISMATCH），暂停结构一致性判断。"
    elif (bg_1d is not None and layer_1d.freshness != "FRESH") or (reg_4h is not None and layer_4h.freshness != "FRESH"):
        alignment_state = "UNKNOWN"
        alignment_note = "1D 背景或 4H 体制存在数据过期/时间戳缺失，暂停一致性判断。"
    elif h4_dir in ("UP", "DOWN") and d1_tone in DAILY:
        plan_opposes_4h = (plan_direction, h4_dir) in (("LONG", "DOWN"), ("SHORT", "UP"))
        bias_matches_4h = (
            (d1_tone == "ABOVE_EMA" and h4_dir == "UP")
            or (d1_tone == "AT_OR_BELOW_EMA" and h4_dir == "DOWN")
        )
        if plan_opposes_4h:
            alignment_state = "CONFLICT"
            alignment_note = "计划方向与 4H 体制相反 · 冲突仅作风险说明，不构成新信号。"
        elif not bias_matches_4h:
            alignment_state = "CONFLICT"
            alignment_note = (
                f"1D EMA10 背景（{DAILY[d1_tone]}）与 4H 体制（{REGIME[h4_dir]}）存在偏向分歧"
                "（1D 仅表示 EMA10 背景偏向，非独立 1D 趋势体制）· 冲突仅作说明，非新信号。"
            )
        else:
            alignment_state = "ALIGNED"
            alignment_note = (
                f"1D EMA10 背景（{DAILY[d1_tone]}）与 4H 体制（{REGIME[h4_dir]}）偏向一致"
                "（1D 为 EMA10 背景偏向，非独立确认的 1D 趋势体制），遵循 Frozen B2 因果管线。"
            )
    elif h4_dir in ("RANGE", "TRANSITION"):
        alignment_state = "PARTIAL"
        alignment_note = f"4H 处于{REGIME[h4_dir]}体制，等待已收盘方向确立。"
    else:
        alignment_state = "UNKNOWN"
        alignment_note = "缺少独立的 1D EMA 背景与 4H 体制已发布分项，保持未知状态（不猜测）。"

    return MtfRegimeViewV1(
        schema=MTF_VIEW_SCHEMA,
        symbol=symbol,
        card_id=card.get("card_id"),
        market_status=market_status,
        plan_direction=plan_direction,
        strategy_id=card.get("strategy_id") or B2_STRATEGY,
        s9_status="DEFAULT_OFF",
        shadow_families_actionable=False,
        shadow_families_observed=tuple(shadow_families),
        evidence_lane=evidence_lane,
        bar_cutoff_ms=bar_cutoff_ms,
        as_of_ms=as_of_ms,
        age_ms=age_ms,
        is_stale=is_stale,
        source_publication_sha256=pub_sha,
        context_source_sha=ctx_source_sha,
        source_digest_mismatch=source_digest_mismatch,
        mismatch_reasons=tuple(mismatch_reasons),
        combined_regime_string=combined_regime,
        alignment_state=alignment_state,
        alignment_note=alignment_note,
        layers=(layer_1d, layer_4h, layer_1h, layer_15m, layer_5m),
    )


COMPACT_BAR_STATE_LABELS = {
    "CLOSED_CONFIRMED": ("gain", "已收盘确认"),
    "CLOSED": ("primary", "已收盘"),
    "PENDING_CLOSE": ("warn", "待收盘"),
    "FORMING_UNCONFIRMED": ("warn", "形成中"),
    "STALE": ("warn", "已过期"),
    "COMBINED_ONLY": ("secondary", "仅组合"),
    "UNKNOWN": ("warn", "时效未知"),
    "UNAVAILABLE": ("secondary", "缺失"),
}
COMPACT_ALIGNMENT_TAGS = {
    "ALIGNED": ("gain", "结构一致"),
    "CONFLICT": ("warn", "结构冲突"),
    "PARTIAL": ("warn", "部分对齐"),
    "UNKNOWN": ("secondary", "结构未知"),
}


def _compact_layer_row(layer: TimeframeLayerState) -> tuple[str, str, str, str | None, str]:
    """Return (short_frame, headline, compact_detail, role, icon) without narrow-label wraps."""
    st_role, st_short = COMPACT_BAR_STATE_LABELS[layer.bar_state]
    role = st_role if st_role in ("gain", "warn", "stop") else "primary"
    icon = _dir_icon_name(layer.direction) or "structure"
    if layer.frame == "5m/Quote":
        frame = "5m"
        if layer.bar_state == "UNAVAILABLE":
            return frame, f"{st_short} · 5m 水位缺失", None, role, icon
        if layer.bar_state == "STALE":
            return frame, f"{st_short} · 5m/盘口过期或异常", None, "warn", "guard"
        if layer.bar_state == "UNKNOWN":
            return frame, f"{st_short} · 5m 水位缺失", None, "warn", "watch"
        return frame, f"{st_short} · 5m 水位有效", None, role, "activity"

    if layer.bar_state == "COMBINED_ONLY":
        return layer.frame, f"{st_short} · 独立 {layer.frame} 未拆分", None, "secondary", "structure"
    if layer.bar_state == "UNAVAILABLE":
        return layer.frame, f"{st_short} · 未发布", None, "secondary", "structure"
    if layer.frame == "15m":
        if layer.bar_state == "CLOSED_CONFIRMED":
            return layer.frame, f"{st_short} · 独立触发", None, role, icon
        if layer.bar_state == "PENDING_CLOSE":
            return layer.frame, f"{st_short} · 待突破确认", None, role, icon
        return layer.frame, f"{st_short} · {_t(layer.headline).removeprefix('15m ')}", None, role, icon
    return layer.frame, f"{st_short} · {_t(layer.headline)}", None, role, icon


def _quote_summary_line(layer_5m: TimeframeLayerState) -> dict:
    """Separate full-width quote field so quote details never wrap inside the 5m frame column."""
    qf = layer_5m.quote_freshness
    if qf == "FRESH" and layer_5m.quote_ts_ms is not None:
        q_state = ui.colored(f"实时 ({_time(layer_5m.quote_ts_ms)})", "gain")
    elif qf == "STALE":
        q_state = ui.colored("盘口过期", "warn")
    elif qf == "FUTURE":
        q_state = ui.colored("时钟异常", "warn")
    elif qf == "UNKNOWN":
        q_state = ui.colored("时间未知", "warn")
    else:
        q_state = ui.colored("盘口缺失", "secondary")

    # Extract concise bid/ask/spread portion from projected detail without repeating long disclaimers.
    parts = [seg.strip() for seg in layer_5m.detail.split("·") if seg.strip()]
    quote_bits = [seg for seg in parts if seg.startswith(("买一", "价差"))]
    text = f"{ui.colored('**盘口**', 'secondary')} · " + " · ".join((*quote_bits, q_state))
    return v6.caption(text, icon="market", role="warn" if qf in ("STALE", "FUTURE", "UNKNOWN") else "secondary")


def render_mtf_regime_card(
    view: MtfRegimeViewV1,
    *,
    action=None,
    notice: str | None = None,
    simulation: bool = False,
) -> dict:
    """Render compact native Feishu Multi-timeframe + Regime Ladder card (Frozen B2 only)."""
    align_role, align_tag = COMPACT_ALIGNMENT_TAGS[view.alignment_state]
    is_sim = simulation or view.evidence_lane == "SYNTHETIC"
    cutoff_txt = f"截点 {_time(view.bar_cutoff_ms)}" if view.bar_cutoff_ms else "截点缺失"
    as_of_txt = f"发布 {_time(view.as_of_ms)}" if view.as_of_ms else "发布时间缺失"
    age_txt = f"{view.age_ms // 1000}秒前" if (view.age_ms is not None and view.age_ms >= 0) else "时效未知"
    has_layer_freshness_issue = any(
        layer.bar_state in ("STALE", "UNKNOWN") or layer.quote_freshness in ("STALE", "FUTURE")
        for layer in view.layers
    )

    title = v6.header(
        f"{view.symbol} · 多周期结构梯",
        subtitle=SIMULATION if is_sim else f"Frozen B2 · {cutoff_txt}",
        template="red" if view.source_digest_mismatch else "orange" if (view.is_stale or has_layer_freshness_issue or view.alignment_state in ("CONFLICT", "PARTIAL")) else "blue",
        icon="structure", status=(align_role, align_tag),
    )
    body: list[dict] = [
        v6.caption(" · ".join(filter(None, (
            SIMULATION if is_sim else None,
            STATES.get(view.market_status, ("secondary", view.market_status))[1],
            as_of_txt,
            age_txt,
        ))), icon="activity", role="secondary"),
    ]
    if notice:
        body.append(v6.callout(_t(notice), "warn", icon="watch"))

    # Top conclusion strictly projected from published states (deduplicated).
    combined_layers = [layer for layer in view.layers[:2] if layer.bar_state == "COMBINED_ONLY"]
    if view.source_digest_mismatch:
        body.append(v6.callout(
            f"源摘要冲突（{', '.join(view.mismatch_reasons)}）· 已阻断上下文对齐，请刷新最新快照。",
            "stop",
            icon="guard",
        ))
    elif view.is_stale:
        body.append(v6.callout("当前快照已过期（STALE）· 仅作历史结构参考，不可作实时触发依据。", "warn", icon="guard"))
    else:
        summary_bits = [_t(view.alignment_note)]
        if combined_layers and view.combined_regime_string:
            summary_bits.append(f"组合口径 {_t(view.combined_regime_string)}（独立 1D/4H 不可用，不拆分推断）")
        if has_layer_freshness_issue:
            summary_bits.append("存在单周期过期或时间戳缺失")
        body.append(v6.callout(
            " · ".join(summary_bits),
            "warn" if has_layer_freshness_issue else (align_role if align_role in ("gain", "warn", "stop") else "primary"),
            icon="structure",
        ))

    # Compact aligned 5-row ladder: 1D / 4H / 1H / 15m / 5m.
    for layer in view.layers:
        frame, headline, detail, role, icon_name = _compact_layer_row(layer)
        body.append(v6.timeframe_step(frame, headline, detail, role, icon_name))

    # Separate short quote field beneath the 5-row ladder.
    if len(view.layers) >= 5:
        body.append(_quote_summary_line(view.layers[4]))

    # Folded per-layer details, exact close timestamps, and quote provenance.
    layer_detail_lines = []
    for layer in view.layers:
        _, st_zh = BAR_STATE_LABELS[layer.bar_state]
        end_txt = f"收盘 {_time(layer.closed_bar_end_ms)}" if layer.closed_bar_end_ms else "无收盘时间戳"
        layer_detail_lines.append(
            f"**{layer.frame}** · {st_zh} · {_t(layer.headline)}{HARD_BREAK}"
            f"{ui.colored(_t(layer.detail) + ' · ' + end_txt, 'secondary')}"
        )
    body.append(v6.panel("各周期明细与收盘时间", "mtf_details",
                         ui.caption(HARD_BREAK.join(layer_detail_lines)), icon="structure"))

    # Folded provenance & Frozen B2 / S9 boundary.
    shadow_txt = (
        f" · 影子家族（不可执行）：{', '.join(view.shadow_families_observed)}"
        if view.shadow_families_observed else ""
    )
    prov_lines = [
        f"**策略边界** · 唯一生效策略 {_t(view.strategy_id)} (Frozen B2) · S9 {_t(view.s9_status)}{shadow_txt} · 渲染层不做策略资格重判。",
        f"卡片 {_fingerprint(view.card_id)} · 发布摘要 {_fingerprint(view.source_publication_sha256)}",
        f"上下文摘要 {_fingerprint(view.context_source_sha)} · 组合口径 {_t(view.combined_regime_string or '无')}",
        f"截点毫秒 {view.bar_cutoff_ms or '缺失'} · 发布毫秒 {view.as_of_ms or '缺失'} · 车道 {view.evidence_lane}",
        "仅使用已发布只读快照，零额外行情请求，零未来函数（No Lookahead）。",
    ]
    body.append(v6.panel("多周期溯源与收盘边界", "mtf_provenance",
                         ui.caption(HARD_BREAK.join(prov_lines)), icon="audit"))

    if action:
        body.append(_actions(
            _button("刷新结构", action("refresh"), icon="refresh", disabled=is_sim),
            _button("机会中心", action("center"), disabled=is_sim),
        ))
        body.append(_button("返回市场全景", action("overview"), disabled=is_sim))

    return _bounded_card(title, body)
