"""Native JSON 2.0 projections for the SOL CLIENT-05 presentation."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import native_card_ui as ui
from .exit_math_view import verify_exit_math
from .feishu_card import (
    DAILY,
    REGIME,
    SIGNAL,
    STRUCTURE,
    _escape_v4_text,
    _safe_text,
    _v4_md,
    _v5_audit_reason,
    _v51_next_eval_condition,
)
from .market_summary_view import format_display_price, translate_summary_reason
from .unified_opportunity_view import (
    DELIVERY_LABEL_AI_DISABLED,
    EXCHANGE_OI_PROVENANCE,
    _exact_decimal_str,
    _observed_open_interest,
    _observed_quote_spread,
    _parse_decimal,
    format_analytical_decimal,
)

UTC8 = timezone(timedelta(hours=8))
STATES = {
    "EXECUTABLE": ("gain", "行情侧达标"), "WATCH": ("warn", "候选观察"),
    "NO_SETUP": ("secondary", "暂无形态"), "INVALID": ("stop", "已失效"),
    "SOURCE_BLOCKED": ("stop", "源阻断"), "NOT_EVALUATED": ("secondary", "待评估"),
    "MISSING_DATA": ("stop", "行情缺失"), "INVALID_DATA": ("stop", "数据无效"),
    "UNSUPPORTED_DATA": ("secondary", "未覆盖"), "EXPIRED": ("warn", "已到期"),
}
AI_LABELS = {
    "NO_EVENT": "暂无研判事件", "AVAILABLE": "可申请", "PENDING": "研判中",
    "POLICY_SKIP": "策略跳过", "FAILED": "研判失败 · 保留确定性结果",
    "COMPLETE": "已完成", "HISTORICAL": "历史研判",
}
SKIP_REASONS = {"timing": "时机不合适", "risk": "风险偏高", "other": "暂不跟踪"}
OI_SPREAD_NOTE = "OI 为交易所时点基础币数量，价差为买一卖一样本。"
B2_STRATEGY = "B2_TREND_SETUP_V1"
HORIZONS = {"INTRADAY": "4–12h", "SWING_SHORT": "24–48h", "SWING_MEDIUM": "72–120h"}
SIMULATION = "模拟行情"


def _t(value):
    return _escape_v4_text(value, max_len=1600)


def _time(stamp, *, date=True):
    return datetime.fromtimestamp(stamp // 1000, UTC8).strftime("%m/%d %H:%M" if date else "%H:%M")


def _price(raw):
    value = _parse_decimal(raw)
    if value is None or value <= 0:
        return None
    if value.adjusted() > 11 or value.adjusted() < -6:
        return f"{value:.4E}"
    return _t(format_display_price(raw))


def _raw(value):
    return _exact_decimal_str(value) or "缺失"


def _id(value):
    return _safe_text(value, bound_id=True) if value else "缺失"


def _metric(raw):
    return _t(format_analytical_decimal(raw))


def _compact_oi(raw, asset):
    value = _parse_decimal(raw)
    if value is None or value < 0:
        return None
    for threshold, suffix in ((Decimal(1_000_000), "M"), (Decimal(1_000), "K")):
        if value >= threshold:
            return f"{value / threshold:.2f}{suffix} {asset}"
    return f"{_metric(raw)} {asset}"


def _fact(label, value):
    return f"{ui.colored(label, 'secondary')}　{value}" if value else ""


def _state(status):
    color, label = STATES[status]
    return ui.colored(label, color)


def _button(label, value, *, primary=False, compact=False):
    return {
        "tag": "button", "text": {"tag": "plain_text", "content": label},
        "type": "primary" if primary else "default",
        "width": "default" if compact else "fill", "behaviors": [{"type": "callback", "value": value}],
    }


def _select(values, initial, action):
    return {
        "tag": "select_static", "placeholder": {"tag": "plain_text", "content": "请选择"},
        "initial_option": initial, "width": "fill",
        "options": [{"text": {"tag": "plain_text", "content": label}, "value": key} for key, label in values],
        "behaviors": [{"type": "callback", "value": action}],
    }


def _actions(*elements, weights=None):
    row = ui.row(*[""] * len(elements), weights=weights)
    for column, element in zip(row["columns"], elements, strict=True):
        column["elements"] = [element]
    return row


def _ai(state, *, thesis=None, contrary=None, title="AI研判"):
    lines = [f"{ui.colored(f'**{title}**', 'ai')} · {AI_LABELS[state]}"]
    if thesis:
        lines.append(_t(thesis))
    if contrary:
        lines.append(f"**反向证据** · {_t(contrary)}")
    return ui.caption("<br>".join(lines), icon="ai", role="ai")


def render_overview(view, *, action=None, selected=None, ai_state="NO_EVENT", review=None, notice=None):
    symbols = view.configured_symbols
    selected = selected if selected in symbols else symbols[0]
    stamp = f"{_time(view.as_of_ms or view.tick_ms)} UTC+8"
    title = ui.header("市场全景 · " + stamp, icon="market")
    quotes = sum(_price(item.latest_price) is not None for item in view.rows)
    coverage = f"{len(symbols)} 币种 · 现价覆盖 {quotes}/{len(symbols)}"
    if view.evidence_lane == "SYNTHETIC":
        coverage = f"{SIMULATION} · {coverage}"
    body = [
        ui.caption(ui.colored(coverage, "secondary")),
        ui.metric_tiles(ui.metric_tile("入场信号", view.executable_count, "gain"),
                     ui.metric_tile("候选观察", view.watch_count, "warn"),
                     ui.metric_tile("暂无形态", view.no_setup_count)),
    ]
    exceptions = [(label, count) for label, count in (
        ("源阻断", view.source_blocked_count), ("信号失效", view.invalid_count),
        ("数据缺失/无效", view.missing_or_invalid_count), ("待评估", view.not_evaluated_count)) if count]
    focus = []
    for item in view.rows:
        if item.disposition in ("EXECUTABLE", "WATCH"):
            name = item.symbol.removesuffix("USDT")
            directional = {"LONG": "做多", "SHORT": "做空"}.get(item.direction)
            focus.append(f"{name} {directional or STATES[item.disposition][1]}")
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    if exceptions:
        body.append(ui.caption(ui.colored(" · ".join(f"{label} {count}" for label, count in exceptions), "warn")))
    if not view.valid_fact_count:
        summary = "采集与发布待恢复"
    elif focus:
        summary = "关注 " + "、".join(focus)
    elif view.no_setup_count == len(symbols):
        summary = "全盘暂无入场条件，等待新形态"
    else:
        summary = "已覆盖标的暂无入场条件"
    body.append(ui.caption(summary + (f" · {view.structure_distribution.bias_label}" if view.valid_fact_count else "")))

    market_rows = []
    for item in view.rows:
        symbol = item.symbol.removesuffix("USDT")
        structure = item.structure_label if item.structure_bucket != "UNAVAILABLE" else None
        if not structure or "1D" not in structure:
            daily = {"ABOVE_EMA": "1D > EMA", "AT_OR_BELOW_EMA": "1D ≤ EMA"}.get(item.daily_tone)
            structure = " · ".join(value for value in (daily, structure) if value)
        change = f"4H {item.change_4h_pct}" if item.change_4h_available and item.change_4h_pct is not None else None
        context = "<br>".join(_t(x) for x in (structure, change) if x)
        price = _price(item.latest_price)
        fee = ui.colored(_t(item.funding_rate) if item.funding_rate else "费率缺失", "secondary")
        reason = item.dominant_blocker_zh
        if item.disposition == "NO_SETUP" and reason == "暂无有效形态":
            reason = None
        direction = {"LONG": "做多", "SHORT": "做空"}.get(item.direction)
        status = _state(item.disposition)
        status_detail = " · ".join(x for x in (direction, _t(reason) if reason else None) if x)
        market_rows.append((
            f"**{symbol}**" + (f"<br>{ui.colored(context, 'secondary')}" if context else ""),
            (f"**{price}**" if price else "价格缺失") + f"<br>{fee}",
            status + (f"<br>{ui.colored(status_detail, 'secondary')}" if status_detail else ""),
        ))
    body.extend(ui.compact_market_table(("币种", "现价 / 资金费率", "状态"), market_rows,
                                     weights=(4, 4, 3), align=(1, 2), separators=True))
    if review or ai_state != "NO_EVENT":
        body.append(_ai(ai_state, thesis=review[0] if review else None,
                        contrary=review[1] if review else None, title="AI速评"))
    if action:
        body.extend([
            _actions(
                _select([(s, s.removesuffix("USDT")) for s in symbols], selected, action("select")),
                _button("查看", action("inspect"), primary=True),
                _button("查看结果" if ai_state == "PENDING" else "AI速评", action("market_ai")),
                weights=(4, 3, 4),
            ),
            _button("刷新", action("refresh"), compact=True),
        ])
    fields = (
        ("OI（基础币）", lambda item: _compact_oi(
            item.observed_oi_base or (item.oi_base if item.oi_provenance == EXCHANGE_OI_PROVENANCE else None),
            item.symbol.removesuffix("USDT"),
        )),
        ("价差", lambda item: _metric(item.observed_spread_usdt)
         if item.observed_spread_usdt is not None else None),
        ("4H ATR", lambda item: _metric(item.atr_4h) if item.atr_4h is not None else None),
    )
    columns = [tuple(project(item) or "缺失" for item in view.rows) for _, project in fields]
    metrics = ui.compact_market_table(
        ("币种", *(name for name, _ in fields)),
        ((symbol.removesuffix("USDT"), *(values[index] for values in columns))
         for index, symbol in enumerate(symbols)),
        weights=(2, 4, 2, 3), align=(1, 2, 3),
    )
    body.append(ui.panel("市场指标详情", "market_metrics", ui.caption(OI_SPREAD_NOTE), *metrics, icon="market"))
    basis = {"B2_ONLY": "仅基础策略覆盖", "MULTI_HORIZON_PARTIAL": "研究观察部分覆盖",
             "MULTI_HORIZON_COMPLETE": "研究观察已覆盖"}[view.horizon_counts.coverage_status]
    audit = [
        f"快照 {_id(view.summary_id)}",
        f"来源 {_id(view.source_publication_sha256)}",
        f"覆盖 {view.coverage_status} · {basis}",
    ]
    audit.extend(f"{item.symbol} · 价格 {_raw(item.latest_price)} ({_t(item.price_source)}) · "
                 f"OI {_raw(item.observed_oi_base or item.oi_base)} · 价差 {_raw(item.observed_spread_usdt)} · "
                 f"费率源 {_t(item.funding_provenance)} · {_t(', '.join(item.raw_reasons))}" for item in view.rows)
    body.append(ui.panel("数据与审计", "source_audit", ui.caption("<br>".join(audit)), icon="audit"))
    return ui.native_card(title, body)


def _structure(card):
    features = card.get("features_view") or {}
    daily = features.get("background_1d") or {}
    h4 = card.get("current_regime_4h") or features.get("regime_4h") or {}
    episode = card.get("episode") or {}
    screen = features.get("screen") or episode.get("family")
    return DAILY.get(daily.get("tone")), h4.get("state"), STRUCTURE.get(h4.get("structure")), SIGNAL.get(screen)


def _regime_label(state):
    return REGIME.get(state) or ("方向不明" if state == "UNCLEAR" else None)


def _reason(view):
    return "、".join(dict.fromkeys(translate_summary_reason(reason) for reason in view.reasons[:3]))


def _market_grid(view, *, card, structure, include_structure=True):
    market = view.market_state
    obs = card.get("card_context") or {}
    quote = (obs.get("quote") or {}).get("values") or {}
    spread = _observed_quote_spread(quote)
    oi = _observed_open_interest(obs)
    if (card.get("plan") or {}).get("schema") in ("B2_MARKET_PLAN_V1", "CLIENT05_ILLUSTRATIVE_COST_V1"):
        spread = spread if spread is not None else market.spread_usdt
        oi = oi if oi is not None else market.oi_base
    data = [
        ("4H ATR", _metric(market.atr_4h) if market.atr_4h else None),
        ("资金费率", _t(market.funding_rate) if market.funding_rate else None),
        ("止损/ATR", _t(market.stop_to_atr_ratio) if market.stop_to_atr_ratio else None),
        ("时点 OI", _compact_oi(oi, view.base_asset)),
        ("报价价差", _metric(spread) if spread is not None else None),
    ]
    if include_structure:
        data.insert(0, ("4H 方向", _regime_label(structure)))
    return [
        ui.row(*(_fact(name, value or "缺失") for name, value in data[start:start + 2]))
        for start in range(0, len(data), 2) if any(value for _, value in data[start:start + 2])
    ]


def _audit(view, card, *, additional=()):
    market = view.market_state
    reasons = " / ".join(_v5_audit_reason(code) for code in view.reasons)
    return ui.panel("数据来源与审计", "source_audit", ui.caption("<br>".join((
        f"卡片 {_id(view.card_id)} · 修订 {view.revision or '快照'}",
        f"发布 {_id(view.source_publication_sha256)} · {_t(view.raw_evidence)}",
        f"原始原因 {reasons or '无'}",
        f"{_t(market.quote_provenance)} · 价格源 {_t(market.price_source)} · 费率源 {_t(market.funding_provenance)}",
        f"4H ATR {_raw(market.atr_4h)} · 1H ATR {_raw(market.atr_1h)} · ATR 源 {_t(market.atr_source)}",
        f"标记 {_raw(market.mark_price)} · OI {_raw(market.oi_base)} · 价差 {_raw(market.spread_usdt)}",
        f"{_t(card.get('strategy', ''))} · 下单关闭",
        OI_SPREAD_NOTE, *additional,
    ))), icon="audit")


def render_opportunity(view, card, *, action=None, ai_state=None, notice=None, pending_action=None):
    daily, h4, geometry, screen = _structure(card)
    status = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
    direction = {"LONG": "做多", "SHORT": "做空"}.get(view.direction)
    simulation = view.evidence_lane == "SYNTHETIC"
    strategy = screen or ("趋势策略" if view.strategy_id == B2_STRATEGY else "策略机会")
    direction_icon = {"LONG": "long", "SHORT": "short"}.get(view.direction)
    title = ui.header(f"{view.symbol} · {direction}" if direction else view.symbol, strategy,
                   template={"LONG": "green", "SHORT": "red"}.get(view.direction, "blue"),
                   icon=direction_icon)
    plan = card.get("plan") or {}
    conditions = card.get("policy") or {}
    hold = (plan.get("funding") or {}).get("holding_horizon_hours", conditions.get("holding_hours"))
    status_line = _state(status)
    if simulation:
        status_line += f" · **{SIMULATION}**"
    stamp = f"{_time(view.evaluated_ms)} UTC+8" if view.evaluated_ms else "评估时间缺失"
    body = [ui.caption(f"{status_line} · {stamp}")]
    timing = []
    if view.expires_at_ms:
        timing.append(f"信号到期 {_time(view.expires_at_ms)}")
    if view.strategy_id == B2_STRATEGY and type(hold) is int and hold > 0:
        timing.append(f"持仓上限 {hold}h")
    if timing:
        body.append(ui.caption(ui.colored(" · ".join(timing), "secondary")))
    current = _price(view.market_state.mark_price)
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    if view.is_terminal:
        body.append(ui.callout(_reason(view) or STATES[status][1], "warn" if status == "EXPIRED" else "stop"))
        if current:
            body.append(ui.caption(f"评估价格 {current} USDT"))
        body.append(ui.caption("等待新信号K线收盘"))
        body.append(_audit(view, card))
        return ui.native_card(title, body)

    reference = _price(view.entry_reference)
    low, high = _price(view.entry_low), _price(view.entry_high)
    entry = f"{low}–{high}" if view.is_entry_band and low and high else reference
    if entry:
        body.extend([ui.caption("入场区间 · USDT" if view.is_entry_band else "参考入场 · USDT"),
                     _v4_md(f"**{entry}**", text_size="heading-1")])
    details = []
    if reference:
        entry_basis = {"FILL": "模型入场", "BAND": "区间保守侧", "REFERENCE": "计划参考"}.get(view.entry_kind, "计划参考")
        if plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1":
            entry_basis = "演示参考"
        details.append(f"{entry_basis} {reference}")
    if current:
        label = {"MARK_PRICE": "标记", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一"}.get(view.market_state.price_source, "快照价格")
        details.append(f"{label} {current}")
    if details:
        body.append(ui.caption(ui.colored(" · ".join(details), "secondary")))
    if not entry and view.market_status == "WATCH":
        body.append(ui.caption("入场区间待建立"))

    fractions = {target.label: target.exit_fraction for target in view.targets if target.exit_fraction is not None}
    math = verify_exit_math(plan, view.direction, fractions, simulation=simulation)
    pair_by_label = {label: (gross, net) for label, gross, net in math.targets}
    show_r = any(target.net_r is not None for target in view.targets)
    stop = _price(view.hard_stop)
    tp1 = pair_by_label.get("TP1")
    tiles = []
    if stop:
        label = "硬止损" + (f" {_t(view.stop_distance_pct)}" if view.stop_distance_pct else "")
        tiles.append(ui.metric_tile(label, stop, "stop", icon="guard"))
    elif invalidation := _price(view.invalidation_price):
        tiles.append(ui.metric_tile("结构失效位", invalidation, "warn", icon="guard"))
    if tp1 is not None:
        tiles.append(ui.metric_tile("TP1 净 R", f"{tp1[1]:.2f}R", "gain", icon="target"))
    if tiles:
        body.append(ui.metric_tiles(*tiles))

    targets = [target for target in view.targets if _price(target.price) is not None]
    if targets:
        body.append(ui.section_header("分批止盈", "allocation"))
        full_fractions = tuple(target.exit_fraction for target in view.targets)
        source_fractions = plan.get("partial_exit_fractions")
        if len(targets) != len(view.targets) or (
            plan.get("schema") == "B2_MARKET_PLAN_V1" and (
                not isinstance(source_fractions, (list, tuple))
                or tuple(map(_parse_decimal, source_fractions)) != full_fractions
            )
        ):
            full_fractions = ()
        body.extend(ui.allocation_bar(full_fractions))
        rows = (
            (_t(target.label), _price(target.price),
             f"{_metric(target.net_r)}R" if target.net_r is not None else "缺失",
             ui.fraction_label(target.exit_fraction) if target.exit_fraction is not None else "未公布")
            for target in targets
        )
        body.extend(ui.compact_market_table(
            ("目标", "价格", "净 R" if math.verified else "来源净 R", "减仓"),
            rows, weights=(2, 4, 3, 3), align=(1, 2, 3), separators=True,
        ))
    if not math.verified and show_r:
        body.append(ui.caption(ui.colored("R 口径未核验", "warn")))
    elif plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1" and math.verified:
        body.append(ui.caption(ui.colored("R 值含演示成本", "secondary")))
    if view.market_status == "WATCH" and (not targets or len(targets) != len(view.targets)):
        body.append(ui.caption("未建立的止盈位待触发后确认"))

    grid = _market_grid(view, card=card, structure=h4)
    if grid:
        body.extend([ui.section_header("风控与行情", "guard"), *grid])
    opposing = (view.direction, h4) in (("LONG", "DOWN"), ("SHORT", "UP"))
    if opposing:
        body.append(ui.callout(f"**方向冲突** · 4H结构与计划相反（{REGIME[h4]}）", "warn"))
    if view.reasons:
        body.append(ui.caption(f"**{'待确认' if view.market_status == 'WATCH' else '风控提示'}** · {_reason(view)}"))
    risk_bits = []
    if view.risk.sizing_status == "OK" and view.risk.quantity is not None:
        risk_bits.append(f"建议仓位 {_metric(view.risk.quantity)} {view.base_asset}")
    if view.risk.effective_risk_budget_usdt is not None:
        risk_bits.append(f"预算 {_metric(view.risk.effective_risk_budget_usdt)} USDT")
    body.append(ui.caption("**仓位与风险** · " + (" · ".join(risk_bits) or "无可用仓位或账户预算")))
    advisory = view.advisory
    if ai_state is None:
        if advisory.state == "VERIFIED":
            ai_state = "COMPLETE"
        elif advisory.state == "FALLBACK":
            ai_state = "FAILED"
        elif advisory.delivery_label == DELIVERY_LABEL_AI_DISABLED or advisory.rejection_note:
            ai_state = "POLICY_SKIP"
        else:
            ai_state = "AVAILABLE" if action and view.market_status in ("WATCH", "EXECUTABLE") else "NO_EVENT"
    complete = ai_state in ("COMPLETE", "HISTORICAL")
    body.append(_ai(ai_state, thesis=advisory.grounded_thesis if complete else None,
                    contrary=next(iter(advisory.contradictory_evidence), None) if complete else None))

    if action and status in ("WATCH", "EXECUTABLE"):
        body.append(_actions(
            _button("关注", action("track")),
            _button("查看结果" if pending_action else "AI研判",
                    action(pending_action or "fast"), primary=True),
            _button("跳过", action("skip_menu")),
        ))
        if status == "EXECUTABLE" and pending_action is None:
            body.append(_button("深度研判", action("deep"), compact=True))

    rationale = []
    if daily:
        rationale.append(f"1D {_t(daily)}")
    if geometry:
        rationale.append(f"4H {_t(geometry)}")
    horizon = HORIZONS.get(view.horizon_lane)
    if horizon or view.strategy_id == B2_STRATEGY:
        rationale.append(f"研究窗口 {horizon or HORIZONS['INTRADAY']}")
    if view.confirmation_line:
        rationale.append(f"15m 确认线 {_price(view.confirmation_line)}")
    if view.market_state.first_obstacle_price:
        rationale.append(f"首道障碍 {_price(view.market_state.first_obstacle_price)}")
    if view.invalidation_price and view.invalidation_price != view.hard_stop:
        rationale.append(f"结构失效位 {_price(view.invalidation_price)} USDT")
    if rationale:
        body.append(ui.panel("策略依据与市场结构", "strategy_details", ui.caption(" · ".join(rationale)), icon="structure"))
    if math.targets:
        outcome_details = [
            ui.caption(_t(math.basis_note)),
            *ui.compact_market_table(
                ("单目标", "毛 R", "净 R"),
                ((label, f"{gross:.2f}", f"{net:.2f}") for label, gross, net in math.targets),
                weights=(5, 2, 2), align=(1, 2),
            ),
        ]
        if math.scenarios:
            outcome_details.extend(ui.compact_market_table(
                ("全仓情景", "毛 R", "净 R"),
                ((label, f"{gross:+.2f}", f"{net:+.2f}") for label, gross, net in math.scenarios),
                weights=(5, 2, 2), align=(1, 2),
            ))
        body.append(ui.panel("分批退出与收益情景", "exit_scenarios", *outcome_details, icon="allocation"))
    full_ai = []
    if complete:
        for label, values in (
            ("其他反向证据", advisory.contradictory_evidence[1:]), ("不确定性", advisory.uncertainty_notes),
            ("失效情形", advisory.failure_scenarios), ("应对条件", (advisory.conditional_playbook,)),
        ):
            if any(values):
                full_ai.append(f"**{label}** · " + "；".join(_t(value) for value in values if value))
    if full_ai:
        body.append(ui.panel("完整AI研判", "ai_details", ui.caption("<br>".join(full_ai)), icon="ai"))
    raw_targets = " / ".join(f"{_t(target.label)}: {_raw(target.price)} 净R {_raw(target.net_r)} "
                             f"减仓 {_raw(target.exit_fraction)}" for target in view.targets)
    audit_details = [
        f"原值入场 {_raw(view.entry_low)}–{_raw(view.entry_high)} · 原值止损 {_raw(view.hard_stop)}",
        raw_targets, f"AI {_id(advisory.advisory_id)}",
    ]
    if show_r and not math.targets:
        audit_details.append(_t(math.basis_note))
    body.append(_audit(view, card, additional=audit_details))
    return ui.native_card(title, body)


def render_inspection(view, card, *, action=None, summary_row=None, notice=None,
                      ai_state="NO_EVENT", review=None):
    daily, h4, geometry, screen = _structure(card)
    market = view.market_state
    stamp = view.source_as_of_ms or view.evaluated_ms
    title = ui.header(f"{view.symbol} · 单币检视", icon="inspect")
    price = _price(market.mark_price)
    basis = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一报价"}.get(market.price_source)
    stamp_label = f"{_time(stamp)} UTC+8" if stamp else "行情时间缺失"
    status_bits = [_state(view.market_status), stamp_label]
    if view.evidence_lane == "SYNTHETIC":
        status_bits.insert(1, SIMULATION)
    body = [ui.caption(" · ".join(status_bits))]
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    if price:
        body.append(_v4_md(f"**{price}** USDT", text_size="heading-1"))
    if basis or not price:
        body.append(ui.caption(ui.colored(basis if price else "价格缺失", "secondary")))
    context = card.get("card_context") or {}
    quote_observation = context.get("quote") or {}
    quote = quote_observation.get("values") or {}
    bid, ask = _price(quote.get("bidPrice")), _price(quote.get("askPrice"))
    if bid and ask:
        body.append(ui.row(_fact("买一", bid), _fact("卖一", ask)))
    frames = (
        ("1D", daily), ("4H", " · ".join(x for x in (_regime_label(h4), geometry) if x) or None),
        ("1H", "待 4H 定向后筛形态" if screen == SIGNAL["REGIME_NOT_DIRECTIONAL"] else screen),
    )
    if any(value for _, value in frames):
        body.extend([ui.section_header("周期结构", "structure"), ui.metric_tiles(*(
            ui.metric_tile(name, _t(value) if value else "缺失", value_size="notation")
            for name, value in frames
        ))])
    grid = _market_grid(view, card=card, structure=h4, include_structure=False)
    if grid:
        body.extend([ui.section_header("行情指标", "market"), *grid])
    if market.volatility_source != "UNAVAILABLE":
        body.append(ui.caption("**波动** · " + _t(market.volatility_label.split(" (", 1)[0])))
    b2 = "基础趋势评估缺失"
    if view.strategy_id == B2_STRATEGY:
        b2 = "趋势策略 · " + (_t(screen) if screen else STATES[view.market_status][1])
    hz = "H3 影子观察暂不可用"
    if summary_row is not None and summary_row.horizon_candidate_count is not None:
        windows = [HORIZONS[lane] for lane in summary_row.horizon_lanes_active if lane in HORIZONS]
        hz = f"H3 影子观察 · {summary_row.horizon_candidate_count} 项"
        if windows:
            hz += f" · {' / '.join(windows)}"
    body.append(ui.caption(f"**策略覆盖** · {b2}<br>{hz} · 仅供研究"))
    reason = _reason(view)
    if view.market_status == "SOURCE_BLOCKED":
        next_condition = "待数据源恢复并重新评估该币种"
    elif "REGIME_NOT_DIRECTIONAL" in view.reasons:
        next_condition = "等待已收盘 4H K线确立方向"
    elif "ONE_HOUR_TREND_NOT_ALIGNED" in view.reasons:
        next_condition = "等待已收盘 1H 结构与 4H 方向对齐"
    elif view.market_status == "WATCH" and view.confirmation_line:
        next_condition = f"观察 15m 收盘对 {_price(view.confirmation_line)} 的确认"
    else:
        next_condition = _v51_next_eval_condition(view)
    body.append(ui.caption("**观察条件** · " + (f"{reason}<br>" if reason else "") + next_condition))
    body.append(_ai(ai_state, thesis=review[0] if review else None, contrary=review[1] if review else None))

    if action:
        body.append(_actions(_button("刷新行情", action("refresh")),
                             _button("查看结果" if ai_state == "PENDING" else "深度分析",
                                     action("inspection_ai"), primary=True)))
    full = []
    age = quote_observation.get("age_ms")
    if type(age) is int and age >= 0 and bid and ask:
        full.append(f"买卖报价在评估时距采集 {age / 1000:g} 秒")
    if market.atr_1h:
        full.append(f"1H ATR {_metric(market.atr_1h)} USDT")
    if summary_row and summary_row.change_4h_available and summary_row.change_4h_pct is not None:
        full.append(f"已收盘 4H {_t(summary_row.change_4h_pct)}")
    body.append(ui.panel("完整行情与指标", "market_details",
                       ui.caption("<br>".join([*full, OI_SPREAD_NOTE]) if full else "暂无更多行情指标"), icon="market"))
    audit = _audit(view, card)
    audit["header"]["title"]["content"] = "数据与审计"
    body.append(audit)
    return ui.native_card(title, body)


def render_skip_confirmation(action, *, simulation=False):
    return ui.native_card(ui.header("跳过机会", "选择原因后记录"), [
        *([ui.caption(SIMULATION)] if simulation else []),
        _actions(*(_button(label, action("skip", reason=code)) for code, label in SKIP_REASONS.items())),
        _button("返回机会", action("candidate"), compact=True),
    ])


def render_unavailable_inspection(summary, row, *, action=None, notice=None):
    stamp = f"{_time(summary.as_of_ms)} UTC+8" if summary.as_of_ms else "行情时间缺失"
    title = ui.header(f"{row.symbol} · 单币检视", icon="inspect")
    status = _state(row.disposition)
    if summary.evidence_lane == "SYNTHETIC":
        status += f" · {SIMULATION}"
    body = [ui.caption(f"{status} · {stamp}")]
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    body.extend([
        ui.caption("价格与周期结构缺失"),
        ui.caption("**观察条件** · " + _t(row.dominant_blocker_zh or "等待有效行情")
              + "<br>待数据发布恢复并重新评估该币种"),
        ui.caption("**策略覆盖** · 基础趋势与 H3 影子观察暂不可评估"),
    ])
    if action:
        body.append(_button("刷新行情", action("refresh"), primary=True, compact=True))
    body.append(ui.panel("数据与审计", "source_audit",
                       ui.caption(f"快照 {_id(summary.summary_id)}<br>原因 {_t(', '.join(row.raw_reasons))}"), icon="audit"))
    return ui.native_card(title, body)
