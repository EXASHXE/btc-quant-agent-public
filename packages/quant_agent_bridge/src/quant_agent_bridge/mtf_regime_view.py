"""Multi-timeframe + Regime Visual Foundation over Frozen B2 causal snapshots (CLIENT-10).

Strictly read-only visualization of existing Frozen B2 published facts (Card A +
validated MarketContextV1). Zero extra market requests, zero lookahead, zero new
indicators, zero renderer-side strategy qualification. S9 remains DEFAULT_OFF and
shadow families are non-eligible.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import native_card_ui as ui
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

ALIGNMENT_LABELS = {
    "ALIGNED": ("gain", "多周期一致"),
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
    "UNAVAILABLE": ("secondary", "缺失 / 不可用"),
}


@dataclass(frozen=True, slots=True)
class TimeframeLayerState:
    frame: str  # "1D", "4H", "1H", "15m", "5m/Quote"
    bar_state: str  # CLOSED_CONFIRMED | CLOSED | PENDING_CLOSE | FORMING_UNCONFIRMED | STALE | COMBINED_ONLY | UNAVAILABLE
    direction: str | None  # UP | DOWN | RANGE | TRANSITION | LONG | SHORT | None
    headline: str
    detail: str
    closed_bar_end_ms: int | None
    source_field: str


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

    # --- Layer 1: 1D Structural Context ---
    d1_dir: str | None = None
    if bg_1d and bg_1d.get("tone") in DAILY:
        tone = bg_1d["tone"]
        d1_dir = "UP" if tone == "ABOVE_EMA" else "DOWN"
        d1_end = bg_1d.get("latest_end_ms") if positive_timestamp(bg_1d.get("latest_end_ms")) else (completeness.get("1d") or {}).get("watermark_ms")
        close_txt = _price(bg_1d.get("close"))
        ema_txt = _price(bg_1d.get("ema10"))
        detail_parts = [f"1D 收盘 {close_txt}" if close_txt else None, f"EMA10 {ema_txt}" if ema_txt else None]
        layer_1d = TimeframeLayerState(
            frame="1D",
            bar_state="STALE" if is_stale else "CLOSED",
            direction=d1_dir,
            headline=DAILY[tone],
            detail=" · ".join(filter(None, detail_parts)) or "已发布日线背景",
            closed_bar_end_ms=d1_end if positive_timestamp(d1_end) else None,
            source_field="features_view.background_1d",
        )
    elif combined_regime:
        # Strict contract: NEVER invent separate 1D EMA/components when only a combined string exists!
        layer_1d = TimeframeLayerState(
            frame="1D",
            bar_state="STALE" if is_stale else "COMBINED_ONLY",
            direction=None,
            headline=f"组合口径 {combined_regime}",
            detail="仅存在 1D|4H 组合标签，未推断独立 1D 分项",
            closed_bar_end_ms=(completeness.get("1d") or {}).get("watermark_ms"),
            source_field="market_context.features.regime.regime_1d_4h",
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
        )

    # --- Layer 2: 4H Current Regime & Structure ---
    h4_dir: str | None = None
    if reg_4h and reg_4h.get("state") in ("UP", "DOWN", "RANGE", "TRANSITION"):
        h4_state = reg_4h["state"]
        h4_dir = h4_state
        h4_struct = STRUCTURE.get(reg_4h.get("structure"))
        h4_end = reg_4h.get("latest_end_ms") if positive_timestamp(reg_4h.get("latest_end_ms")) else (completeness.get("4h") or {}).get("watermark_ms")
        layer_4h = TimeframeLayerState(
            frame="4H",
            bar_state="STALE" if is_stale else "CLOSED",
            direction=h4_dir,
            headline=REGIME.get(h4_state, h4_state),
            detail=h4_struct or "4H 摆动结构未标注",
            closed_bar_end_ms=h4_end if positive_timestamp(h4_end) else None,
            source_field="current_regime_4h",
        )
    elif combined_regime:
        layer_4h = TimeframeLayerState(
            frame="4H",
            bar_state="STALE" if is_stale else "COMBINED_ONLY",
            direction=None,
            headline=f"组合口径 {combined_regime}",
            detail="仅存在 1D|4H 组合标签，未推断独立 4H 分项",
            closed_bar_end_ms=(completeness.get("4h") or {}).get("watermark_ms"),
            source_field="market_context.features.regime.regime_1d_4h",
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
        )

    # --- Layer 3: 1H Setup / Pullback / Early Continuation ---
    h1_end = (
        sig_1h.get("bar_end_ms")
        if sig_1h and positive_timestamp(sig_1h.get("bar_end_ms"))
        else (completeness.get("1h") or {}).get("watermark_ms")
    )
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
        layer_1h = TimeframeLayerState(
            frame="1H",
            bar_state="STALE" if is_stale else "CLOSED",
            direction=plan_direction if family else None,
            headline=headline,
            detail=" · ".join(details_1h) or "基于已收盘 1H K线筛选",
            closed_bar_end_ms=h1_end if positive_timestamp(h1_end) else None,
            source_field="features_view.screen",
        )
    else:
        layer_1h = TimeframeLayerState(
            frame="1H",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="1H 筛选状态缺失",
            detail="未发布 1H 形态字段",
            closed_bar_end_ms=h1_end if positive_timestamp(h1_end) else None,
            source_field="ABSENT",
        )

    # --- Layer 4: 15m Confirmed-Close Trigger / Pending Confirmation ---
    m15_end = (completeness.get("15m") or {}).get("watermark_ms")
    ep_state = card.get("episode_state")
    conf_line = _price(episode.get("confirmation_line"))
    trigger_bar = episode.get("trigger_bar") or card.get("trigger_bar")
    if isinstance(trigger_bar, dict) and positive_timestamp(trigger_bar.get("end_ms")):
        m15_end = trigger_bar["end_ms"]

    if ep_state == "TRIGGERED" or "INDEPENDENT_15M_CONFIRMED" in reasons or market_status == "EXECUTABLE":
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state="STALE" if is_stale else "CLOSED_CONFIRMED",
            direction=plan_direction,
            headline="15m 已收盘确认触发",
            detail=(f"确认线 {conf_line} USDT · 独立收盘成立" if conf_line else "独立 15m 已收盘确认"),
            closed_bar_end_ms=m15_end if positive_timestamp(m15_end) else None,
            source_field="episode_state/reasons",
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
        detail_15m = f"确认线 {conf_line} USDT · {pending_note}" if conf_line else pending_note
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state="STALE" if is_stale else "PENDING_CLOSE",
            direction=plan_direction,
            headline="15m 待收盘确认",
            detail=detail_15m,
            closed_bar_end_ms=m15_end if positive_timestamp(m15_end) else None,
            source_field="episode_state/confirmation_line",
        )
    elif ep_state == "INVALID" or market_status == "INVALID":
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state="CLOSED",
            direction=None,
            headline="15m 触发已失效",
            detail="结构或条件失效，不再触发",
            closed_bar_end_ms=m15_end if positive_timestamp(m15_end) else None,
            source_field="episode_state",
        )
    else:
        layer_15m = TimeframeLayerState(
            frame="15m",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="无 15m 触发计划",
            detail="当前无活跃候选触发线",
            closed_bar_end_ms=m15_end if positive_timestamp(m15_end) else None,
            source_field="ABSENT",
        )

    # --- Layer 5: 5m & Quote Actionability ---
    m5_end = (completeness.get("5m") or {}).get("watermark_ms")
    card_ctx = card.get("card_context") or {}
    quote_obs = card_ctx.get("quote") or {}
    quote_vals = quote_obs.get("values") if isinstance(quote_obs.get("values"), dict) else {}
    quote_ts = quote_obs.get("event_ms") or quote_obs.get("available_ms") or as_of_ms
    quote_age_ms = (now_ms - quote_ts) if positive_timestamp(quote_ts) else None
    spread = _observed_quote_spread(quote_vals)
    bid = _price(quote_vals.get("bidPrice"))
    ask = _price(quote_vals.get("askPrice"))
    has_5m_or_quote = bool(spread is not None or (bid and ask) or positive_timestamp(m5_end))

    if not has_5m_or_quote:
        layer_5m = TimeframeLayerState(
            frame="5m/Quote",
            bar_state="UNAVAILABLE",
            direction=None,
            headline="5m 与盘口快照缺失",
            detail="当前快照未提供买卖一价差或 5m 水位",
            closed_bar_end_ms=None,
            source_field="ABSENT",
        )
    else:
        q_stale = is_stale or quote_age_ms is None or quote_age_ms < 0 or quote_age_ms > max_quote_age_ms
        bits_5m = []
        if bid and ask:
            bits_5m.append(f"买一 {bid} / 卖一 {ask}")
        if spread is not None:
            bits_5m.append(f"价差 {_metric(spread)} USDT")
        if "ADVERSE_5M_MOMENTUM" in reasons:
            bits_5m.append("5m 动能逆向")
        if "OUTSIDE_ENTRY_ZONE" in reasons:
            bits_5m.append("现价偏离入场区")
        if "REFERENCE_LIQUIDITY_INSUFFICIENT" in reasons:
            bits_5m.append("参考流动性不足")
        layer_5m = TimeframeLayerState(
            frame="5m/Quote",
            bar_state="STALE" if q_stale else "CLOSED",
            direction=None,
            headline="盘口/5m 已过期" if q_stale else "5m 与盘口可执行参考",
            detail=" · ".join(bits_5m) or "已收盘 5m 水位有效",
            closed_bar_end_ms=m5_end if positive_timestamp(m5_end) else (quote_ts if positive_timestamp(quote_ts) else None),
            source_field="card_context.quote/candle_completeness.5m",
        )

    # --- Alignment / Conflict / Unknown strictly from published facts ---
    if source_digest_mismatch:
        alignment_state = "UNKNOWN"
        alignment_note = "源摘要不一致（SOURCE_DIGEST_MISMATCH），暂停结构一致性判断。"
    elif h4_dir in ("UP", "DOWN") and d1_dir in ("UP", "DOWN"):
        plan_opposes_4h = (plan_direction, h4_dir) in (("LONG", "DOWN"), ("SHORT", "UP"))
        if plan_opposes_4h:
            alignment_state = "CONFLICT"
            alignment_note = "计划方向与 4H 结构相反 · 冲突仅作风险说明，不构成新信号。"
        elif d1_dir != h4_dir:
            alignment_state = "CONFLICT"
            alignment_note = f"1D 背景（{DAILY[bg_1d['tone']]}）与 4H 方向（{REGIME[h4_dir]}）存在周期分歧 · 冲突仅作说明，非新信号。"
        else:
            alignment_state = "ALIGNED"
            alignment_note = f"1D 与 4H 方向一致（{REGIME[h4_dir]}），遵循 Frozen B2 因果管线。"
    elif h4_dir in ("RANGE", "TRANSITION"):
        alignment_state = "PARTIAL"
        alignment_note = f"4H 处于{REGIME[h4_dir]}状态，等待已收盘方向确立。"
    else:
        alignment_state = "UNKNOWN"
        alignment_note = "缺少独立的 1D/4H 已发布分项，保持未知状态（不猜测）。"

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


def render_mtf_regime_card(
    view: MtfRegimeViewV1,
    *,
    action=None,
    notice: str | None = None,
    simulation: bool = False,
) -> dict:
    """Render compact native Feishu Multi-timeframe + Regime Ladder card (Frozen B2 only)."""
    align_role, align_zh = ALIGNMENT_LABELS[view.alignment_state]
    is_sim = simulation or view.evidence_lane == "SYNTHETIC"
    cutoff_txt = f"截点 {_time(view.bar_cutoff_ms)}" if view.bar_cutoff_ms else "截点缺失"
    as_of_txt = f"发布 {_time(view.as_of_ms)}" if view.as_of_ms else "发布时间缺失"
    age_txt = f"{view.age_ms // 1000}秒前" if (view.age_ms is not None and view.age_ms >= 0) else "时效未知"

    title = ui.header(
        f"{view.symbol} · 多周期结构梯",
        subtitle=SIMULATION if is_sim else f"Frozen B2 唯一实盘基线 · {cutoff_txt}",
        template="orange" if view.source_digest_mismatch or view.is_stale else "blue",
        icon=ui.semantic_icon("structure"),
        status=(align_role, align_zh),
    )
    body: list[dict] = [
        ui.caption(ui.colored(
            " · ".join(filter(None, (
                SIMULATION if is_sim else None,
                STATES.get(view.market_status, ("secondary", view.market_status))[1],
                as_of_txt,
                age_txt,
            ))),
            "secondary",
        )),
    ]
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    if view.source_digest_mismatch:
        body.append(ui.callout(
            f"源摘要冲突（{', '.join(view.mismatch_reasons)}）· 已阻断上下文对齐，请刷新最新快照。",
            "stop",
            icon="guard",
        ))
    elif view.is_stale:
        body.append(ui.callout("当前快照已过期（STALE）· 仅作历史结构参考，不可作实时触发依据。", "warn"))

    body.append(ui.callout(_t(view.alignment_note), align_role if align_role in ("gain", "warn", "stop") else "warn"))

    body.append(ui.section_header("1D → 4H → 1H → 15m → 5m/盘口 因果阶梯", "structure"))
    for idx, layer in enumerate(view.layers):
        if idx > 0:
            body.append(ui.divider())
        st_role, st_zh = BAR_STATE_LABELS[layer.bar_state]
        icon_name = _dir_icon_name(layer.direction)
        end_txt = f"收盘 {_time(layer.closed_bar_end_ms)}" if layer.closed_bar_end_ms else "无收盘时间戳"
        line = ui.caption(
            f"**{layer.frame}** · {ui.colored(st_zh, st_role)} · **{_t(layer.headline)}**{HARD_BREAK}"
            f"{ui.colored(_t(layer.detail) + ' · ' + end_txt, 'secondary')}",
            icon=icon_name,
            role="gain" if icon_name == "long" else ("stop" if icon_name == "short" else None),
        )
        body.append(line)

    # Explicit Frozen B2 & S9=DEFAULT_OFF boundary notice
    shadow_txt = (
        f" · 影子家族（不可执行）：{', '.join(view.shadow_families_observed)}"
        if view.shadow_families_observed else ""
    )
    body.append(ui.caption(
        f"**策略边界** · 唯一生效策略 `{view.strategy_id}` (Frozen B2) · "
        f"S9 `{view.s9_status}`{shadow_txt} · 渲染层不做策略资格重判。"
    ))

    prov_lines = [
        f"卡片 {_fingerprint(view.card_id)} · 发布摘要 {_fingerprint(view.source_publication_sha256)}",
        f"上下文摘要 {_fingerprint(view.context_source_sha)} · 组合口径 {_t(view.combined_regime_string or '无')}",
        f"截点毫秒 {view.bar_cutoff_ms or '缺失'} · 发布毫秒 {view.as_of_ms or '缺失'} · 车道 {view.evidence_lane}",
        "仅使用已发布只读快照，零额外行情请求，零未来函数（No Lookahead）。",
    ]
    body.append(ui.panel("多周期溯源与收盘边界", "mtf_provenance",
                         ui.caption(HARD_BREAK.join(prov_lines)), icon="audit"))

    if action:
        body.append(_actions(
            _button("刷新结构", action("refresh"), icon="refresh", disabled=is_sim),
            _button("机会中心", action("center"), disabled=is_sim),
            _button("市场全景", action("overview"), disabled=is_sim),
        ))

    return _bounded_card(title, body)
