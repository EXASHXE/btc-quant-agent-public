"""Native JSON 2.0 projections for the SOL CLIENT-05 presentation."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .exit_math_view import verify_exit_math
from .feishu_card import (
    DAILY,
    REGIME,
    SIGNAL,
    STRUCTURE,
    _escape_v4_text,
    _format_pct_trim,
    _safe_text,
    _v4_collapsible,
    _v4_md,
    _v5_audit_reason,
    _v5_card,
    _v5_columns,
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
    "EXECUTABLE": ("green", "行情侧达标"), "WATCH": ("orange", "候选观察"),
    "NO_SETUP": ("grey-600", "暂无形态"), "INVALID": ("red", "已失效"),
    "SOURCE_BLOCKED": ("red", "源阻断"), "NOT_EVALUATED": ("grey-600", "待评估"),
    "MISSING_DATA": ("red", "行情缺失"), "INVALID_DATA": ("red", "数据无效"),
    "UNSUPPORTED_DATA": ("grey-600", "未覆盖"), "EXPIRED": ("orange", "已到期"),
}
AI_LABELS = {
    "NO_EVENT": "暂无研判事件", "AVAILABLE": "可申请", "PENDING": "研判中",
    "POLICY_SKIP": "策略跳过", "FAILED": "研判失败 · 保留确定性结果",
    "COMPLETE": "已完成", "HISTORICAL": "历史研判",
}
SKIP_REASONS = {"timing": "时机不合适", "risk": "风险偏高", "other": "暂不跟踪"}
OI_SPREAD_NOTE = "OI 为交易所时点基础币数量，价差为买一卖一样本。"
B2_STRATEGY = "B2_TREND_SETUP_V1"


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


def _header(title, subtitle, *, color="blue", simulation=False):
    return {
        "template": color,
        "title": {"tag": "plain_text", "content": title},
        "subtitle": {"tag": "plain_text", "content": f"{'SIMULATION · ' if simulation else ''}{subtitle}"},
    }


def _colored(text, color):
    return f"<font color='{color}'>{text}</font>"


def _row(*cells, weights=None, align=()):
    result = _v5_columns(tuple(cells), weights=weights or (1,) * len(cells))
    for index, column in enumerate(result["columns"]):
        if index in align:
            column["elements"][0]["text_align"] = "right"
    return result


def _tiles(*pairs):
    row = _row(*[""] * len(pairs))
    for column, (label, value, color) in zip(row["columns"], pairs, strict=True):
        column.update(background_style="grey", padding="5px 7px", vertical_spacing="0px")
        column["elements"] = [
            _v4_md(_colored(label, "grey-600"), text_size="notation"),
            _v4_md(_colored(f"**{value}**", color), text_size="heading-2"),
        ]
    return row


def _panel(title, key, *elements):
    return _v4_collapsible(title, list(elements), element_id=key)


def _line(text):
    return _v4_md(text, text_size="notation")


def _fact(label, value):
    return f"{_colored(label, 'grey-600')}　{value}" if value else ""


def _state(status):
    color, label = STATES[status]
    return _colored(label, color)


def _button(label, value, *, primary=False):
    return {
        "tag": "button", "text": {"tag": "plain_text", "content": label},
        "type": "primary" if primary else "default",
        "width": "fill", "behaviors": [{"type": "callback", "value": value}],
    }


def _select(values, initial, action):
    return {
        "tag": "select_static", "placeholder": {"tag": "plain_text", "content": "请选择"},
        "initial_option": initial, "width": "fill",
        "options": [{"text": {"tag": "plain_text", "content": label}, "value": key} for key, label in values],
        "behaviors": [{"type": "callback", "value": action}],
    }


def _actions(*elements):
    row = _row(*[""] * len(elements))
    for column, element in zip(row["columns"], elements, strict=True):
        column["elements"] = [element]
    return row


def _ai(state, *, thesis=None, contrary=None):
    lines = [f"**AI研判** · {AI_LABELS[state]}"]
    if thesis:
        lines.append(_t(thesis))
    if contrary:
        lines.append(f"**反向证据** · {_t(contrary)}")
    return _line("\n".join(lines))


def render_overview(view, *, action=None, selected=None, ai_state="NO_EVENT", review=None, notice=None):
    symbols = view.configured_symbols
    selected = selected if selected in symbols else symbols[0]
    simulation = view.evidence_lane == "SYNTHETIC"
    header = _header("市场全景 | QUANT", f"{_time(view.as_of_ms or view.tick_ms)} UTC+8 · {len(symbols)}币种",
                     simulation=simulation)
    body = [_tiles(("入场信号", str(view.executable_count), "green"),
                   ("候选观察", str(view.watch_count), "orange"),
                   ("暂无形态", str(view.no_setup_count), "grey-950"))]
    exceptions = [(label, count) for label, count in (
        ("源阻断", view.source_blocked_count), ("信号失效", view.invalid_count),
        ("数据缺失/无效", view.missing_or_invalid_count), ("待评估", view.not_evaluated_count)) if count]
    focus = []
    for row in view.rows:
        if row.disposition in ("EXECUTABLE", "WATCH"):
            name = row.symbol.removesuffix("USDT")
            directional = {"LONG": "做多", "SHORT": "做空"}.get(row.direction, "")
            focus.append(f"{name} {directional or STATES[row.disposition][1]}")
    if notice:
        body.append(_line(_colored(_t(notice), "orange")))
    if exceptions:
        body.append(_line(_colored(" · ".join(f"{label} {count}" for label, count in exceptions), "orange")))
    if not view.valid_fact_count:
        summary = "采集与发布待恢复"
    elif focus:
        summary = "关注 " + "、".join(focus)
    elif view.no_setup_count == len(symbols):
        summary = "全盘暂无入场条件，等待新形态"
    else:
        summary = "已覆盖标的暂无入场条件"
    body.append(_line(summary + (f" · {view.structure_distribution.bias_label}" if view.valid_fact_count else "")))

    for row in view.rows:
        symbol = row.symbol.removesuffix("USDT")
        structure = row.structure_label if row.structure_bucket != "UNAVAILABLE" else None
        if not structure or "1D" not in structure:
            daily = {"ABOVE_EMA": "1D > EMA", "AT_OR_BELOW_EMA": "1D ≤ EMA"}.get(row.daily_tone)
            structure = " · ".join(value for value in (daily, structure) if value)
        change = f"4H {row.change_4h_pct}" if row.change_4h_available and row.change_4h_pct is not None else None
        context = " · ".join(_t(x) for x in (structure, change) if x)
        price = _price(row.latest_price)
        fee = _colored(_t(row.funding_rate) if row.funding_rate else "费率缺失", "grey-600")
        price_cell = (f"**{price}**" if price else "价格缺失") + f"\n{fee}"
        reason = row.dominant_blocker_zh
        if reason == "暂无有效形态" and row.disposition == "NO_SETUP":
            reason = None
        body.append(_row(
            f"**{symbol}**" + (f"\n{_colored(context, 'grey-600')}" if context else ""),
            price_cell, _state(row.disposition) + (f"\n{_t(reason)}" if reason else ""),
            weights=(7, 6, 6), align=(1, 2),
        ))

    as_of = view.as_of_ms
    quotes = sum(row.latest_price is not None for row in view.rows)
    basis = {"B2_ONLY": "仅基础策略覆盖", "MULTI_HORIZON_PARTIAL": "研究观察部分覆盖",
             "MULTI_HORIZON_COMPLETE": "研究观察已覆盖"}[view.horizon_counts.coverage_status]
    body.append(_line(f"**盘面结论** · {basis} · AI{AI_LABELS[ai_state]}"))
    body.append(_line(f"价格覆盖 {quotes}/{len(symbols)}" + (f" · 更新 {_time(as_of, date=False)}" if as_of else "")))
    if review:
        body.append(_line(_t(review[0]) + ("\n**局限** · " + _t(review[1]) if review[1] else "")))
    fields = (
        ("OI（基础币）", lambda row: _compact_oi(
            row.observed_oi_base or (row.oi_base if row.oi_provenance == EXCHANGE_OI_PROVENANCE else None),
            row.symbol.removesuffix("USDT"),
        )),
        ("价差", lambda row: _metric(row.observed_spread_usdt)
         if row.observed_spread_usdt is not None else None),
        ("4H ATR", lambda row: _metric(row.atr_4h) if row.atr_4h is not None else None),
    )
    columns = [(name, tuple(project(row) for row in view.rows)) for name, project in fields]
    columns = [(name, values) for name, values in columns if any(value is not None for value in values)]
    metrics = []
    if columns:
        metrics.append(_row("**币种**", *(f"**{name}**" for name, _ in columns)))
        for index, symbol in enumerate(symbols):
            metrics.append(_row(symbol.removesuffix("USDT"), *(values[index] or "缺失" for _, values in columns)))
        if any(name in ("OI（基础币）", "价差") for name, _ in columns):
            metrics.append(_line(OI_SPREAD_NOTE))
    if metrics:
        body.append(_panel("市场指标详情", "market_metrics", *metrics))
    audit = [
        f"快照 {_id(view.summary_id)}",
        f"来源 {_id(view.source_publication_sha256)}",
        f"覆盖 {view.coverage_status} · 研究窗口 {view.horizon_counts.coverage_status}",
    ]
    audit.extend(f"{row.symbol} · 价格 {_raw(row.latest_price)} ({_t(row.price_source)}) · "
                 f"OI {_raw(row.observed_oi_base or row.oi_base)} · 价差 {_raw(row.observed_spread_usdt)} · "
                 f"费率源 {_t(row.funding_provenance)} · {_t(', '.join(row.raw_reasons))}" for row in view.rows)
    body.append(_panel("数据与审计", "source_audit", _line("\n".join(audit))))
    if action:
        body.append(_actions(
            _select([(s, s.removesuffix("USDT")) for s in symbols], selected, action("select")),
            _button("查看", action("inspect"), primary=True),
            _button("查看结果" if ai_state == "PENDING" else "AI速评", action("market_ai")),
        ))
        body.append(_actions(_button("刷新", action("refresh"))))
    return _v5_card(header, body)


def _structure(card):
    features = card.get("features_view") or {}
    daily = features.get("background_1d") or {}
    h4 = card.get("current_regime_4h") or features.get("regime_4h") or {}
    episode = card.get("episode") or {}
    screen = features.get("screen") or episode.get("family")
    return DAILY.get(daily.get("tone")), h4.get("state"), STRUCTURE.get(h4.get("structure")), SIGNAL.get(screen)


def _reason(view):
    return "、".join(dict.fromkeys(translate_summary_reason(reason) for reason in view.reasons[:3]))


def _market_grid(view, *, card, structure):
    market = view.market_state
    obs = card.get("card_context") or {}
    quote = (obs.get("quote") or {}).get("values") or {}
    spread = _observed_quote_spread(quote)
    oi = _observed_open_interest(obs)
    if (card.get("plan") or {}).get("schema") in ("B2_MARKET_PLAN_V1", "CLIENT05_ILLUSTRATIVE_COST_V1"):
        spread = spread if spread is not None else market.spread_usdt
        oi = oi if oi is not None else market.oi_base
    data = [
        ("4H 方向", REGIME.get(structure)), ("4H ATR", _metric(market.atr_4h) if market.atr_4h else None),
        ("资金费率", _t(market.funding_rate) if market.funding_rate else None),
        ("止损/ATR", _t(market.stop_to_atr_ratio) if market.stop_to_atr_ratio else None),
        ("时点 OI", _compact_oi(oi, view.base_asset)),
        ("报价价差", _metric(spread) if spread is not None else None),
    ]
    rows = [_row(*[_fact(name, value) for name, value in data[start:start+2]])
            for start in range(0, len(data), 2) if any(value for _, value in data[start:start+2])]
    missing = [label for label, value in data if value is None and label not in ("止损/ATR", "4H 方向")]
    if missing:
        rows.append(_line("暂缺 " + "、".join(missing)))
    if spread is not None or oi is not None:
        rows.append(_line(_colored(OI_SPREAD_NOTE, "grey-600")))
    return rows


def _audit(view, card, *, additional=()):
    market = view.market_state
    reasons = " / ".join(_v5_audit_reason(code) for code in view.reasons)
    return _panel("数据来源与审计", "source_audit", _line("\n".join((
        f"卡片 {_id(view.card_id)} · 修订 {view.revision or '快照'}",
        f"发布 {_id(view.source_publication_sha256)} · {_t(view.raw_evidence)}",
        f"原始原因 {reasons or '无'}",
        f"{_t(market.quote_provenance)} · 价格源 {_t(market.price_source)} · 费率源 {_t(market.funding_provenance)}",
        f"4H ATR {_raw(market.atr_4h)} · 1H ATR {_raw(market.atr_1h)} · ATR 源 {_t(market.atr_source)}",
        f"标记 {_raw(market.mark_price)} · OI {_raw(market.oi_base)} · 价差 {_raw(market.spread_usdt)}",
        f"{_t(card.get('strategy', ''))} · 下单关闭",
        *additional,
    ))))


def render_opportunity(view, card, *, action=None, ai_state=None, notice=None, pending_action=None):
    daily, h4, geometry, screen = _structure(card)
    status = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
    direction = {"LONG": "做多", "SHORT": "做空"}.get(view.direction)
    simulation = view.evidence_lane == "SYNTHETIC"
    strategy = screen or ("B2 趋势" if view.strategy_id == B2_STRATEGY else "策略机会")
    when = f"{_time(view.evaluated_ms)} UTC+8" if view.evaluated_ms else "评估时间缺失"
    header = _header(f"{view.symbol} {direction or ''}".strip(),
                     f"{strategy} · {STATES[status][1]} · {when}",
                     color={"LONG": "green", "SHORT": "red"}.get(view.direction, "blue"),
                     simulation=simulation)
    plan = card.get("plan") or {}
    conditions = card.get("policy") or {}
    hold = (plan.get("funding") or {}).get("holding_horizon_hours", conditions.get("holding_hours"))
    header_facts = []
    if view.expires_at_ms:
        header_facts.append(f"信号到期 {_time(view.expires_at_ms)}")
    if view.strategy_id == B2_STRATEGY and type(hold) is int and 0 < hold <= 12:
        header_facts.append(f"持仓上限 {hold}h")
    current = _price(view.market_state.mark_price)
    if notice:
        header_facts.insert(0, _colored(_t(notice), "orange"))
    body = [_line(" · ".join(header_facts))] if header_facts else []
    if view.is_terminal:
        body.append(_line(_colored(_reason(view) or STATES[status][1], "red")))
        if current:
            body.append(_line(f"评估价格 {current} USDT"))
        body.append(_line("等待新信号K线收盘"))
        body.append(_audit(view, card))
        if simulation:
            body.append(_line("SIMULATION · 未执行"))
        return _v5_card(header, body)

    reference = _price(view.entry_reference)
    low, high = _price(view.entry_low), _price(view.entry_high)
    entry = f"{low}–{high}" if view.is_entry_band and low and high else reference
    if entry:
        body.extend([_line("入场区间 · USDT" if view.is_entry_band else "参考入场 · USDT"),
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
        body.append(_line(" · ".join(details)))
    if not entry and view.market_status == "WATCH":
        body.append(_line("入场区间待建立"))

    fractions = {target.label: target.exit_fraction for target in view.targets if target.exit_fraction is not None}
    math = verify_exit_math(plan, view.direction, fractions, simulation=simulation)
    pair_by_label = {label: (gross, net) for label, gross, net in math.targets}
    show_r = any(target.net_r is not None for target in view.targets)
    stop = _price(view.hard_stop)
    tp1 = pair_by_label.get("TP1")
    tiles = []
    if stop:
        label = "硬止损" + (f" {_t(view.stop_distance_pct)}" if view.stop_distance_pct else "")
        tiles.append((label, stop, "red"))
    elif view.invalidation_price:
        tiles.append(("结构失效位", _price(view.invalidation_price), "orange"))
    if tp1 is not None:
        tiles.append(("TP1 净 R", f"{tp1[1]:.2f}R", "blue"))
    if tiles:
        body.append(_tiles(*tiles))

    prices = [target for target in view.targets if target.price is not None]
    if prices:
        allocation = any(target.exit_fraction is not None for target in prices)
        header_r = "净 R" if math.verified else "来源净 R"
        headings = ["**目标**", "**价格**"] + ([f"**{header_r}**"] if show_r else []) + (["**减仓**"] if allocation else [])
        body.append(_row(*headings, align=range(1, len(headings))))
        for target in prices:
            cells = [target.label, _price(target.price)]
            if show_r:
                cells.append(f"{_metric(target.net_r)}R" if target.net_r is not None else "待核")
            if allocation:
                cells.append(_format_pct_trim(target.exit_fraction) if target.exit_fraction is not None else "未公布")
            body.append(_row(*cells, align=range(1, len(cells))))
    if not math.verified and show_r:
        body.append(_line(_colored(_t(math.basis_note), "orange")))
    elif plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1" and math.verified:
        body.append(_line(_t(math.basis_note)))
    if view.market_status == "WATCH" and (not prices or len(prices) != len(view.targets)):
        body.append(_line("未建立的止盈位待触发后确认"))

    body.extend(_market_grid(view, card=card, structure=h4))
    opposing = (view.direction, h4) in (("LONG", "DOWN"), ("SHORT", "UP"))
    if opposing:
        body.append(_line(_colored("方向冲突 · 4H结构与计划相反", "orange")))
    if view.reasons:
        body.append(_line(f"**{'待确认' if view.market_status == 'WATCH' else '风控提示'}** · {_reason(view)}"))
    risk_bits = []
    if view.risk.sizing_status == "OK" and view.risk.quantity is not None:
        risk_bits.append(f"建议仓位 {_metric(view.risk.quantity)} {view.base_asset}")
    if view.risk.effective_risk_budget_usdt is not None:
        risk_bits.append(f"预算 {_metric(view.risk.effective_risk_budget_usdt)} USDT")
    body.append(_line("**仓位与风险** · " + (" · ".join(risk_bits) or "无可用仓位或账户预算")))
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

    rationale = []
    if daily:
        rationale.append(f"1D {_t(daily)}")
    if geometry:
        rationale.append(f"4H {_t(geometry)}")
    if view.horizon_lane == "INTRADAY" or view.strategy_id == B2_STRATEGY:
        rationale.append("日内研究窗口 4–12h")
    if view.confirmation_line:
        rationale.append(f"15m 确认线 {_price(view.confirmation_line)}")
    if view.market_state.first_obstacle_price:
        rationale.append(f"首道障碍 {_price(view.market_state.first_obstacle_price)}")
    if view.invalidation_price and view.invalidation_price != view.hard_stop:
        rationale.append(f"结构失效位 {_price(view.invalidation_price)} USDT")
    if rationale:
        body.append(_panel("策略依据与市场结构", "strategy_details", _line(" · ".join(rationale))))
    if math.verified and math.scenarios:
        body.append(_panel("分批退出与收益情景", "exit_scenarios",
                           _line("全仓情景 · " + _t(math.basis_note)),
                           _row("**情景**", "**毛 R**", "**净 R**", weights=(6, 3, 3), align=(1, 2)),
                           *(_row(label, f"{gross:+.2f}", f"{net:+.2f}", weights=(6, 3, 3), align=(1, 2))
                             for label, gross, net in math.scenarios)))
    full_ai = []
    if complete:
        for label, values in (
            ("其他反向证据", advisory.contradictory_evidence[1:]), ("不确定性", advisory.uncertainty_notes),
            ("失效情形", advisory.failure_scenarios), ("应对条件", (advisory.conditional_playbook,)),
        ):
            if any(values):
                full_ai.append(f"**{label}** · " + "；".join(_t(value) for value in values if value))
    if full_ai:
        body.append(_panel("完整AI研判", "ai_details", _line("\n".join(full_ai))))
    raw_targets = " / ".join(f"{_t(target.label)}: {_raw(target.price)} 净R {_raw(target.net_r)}" for target in view.targets)
    body.append(_audit(view, card, additional=(f"原值入场 {_raw(view.entry_low)}–{_raw(view.entry_high)} · 原值止损 {_raw(view.hard_stop)}",
                                              raw_targets, f"AI {_id(advisory.advisory_id)}")))
    if action and status in ("WATCH", "EXECUTABLE"):
        body.append(_actions(
            _button("关注", action("track")),
            _button("查看结果" if pending_action else "AI研判",
                    action(pending_action or "fast"), primary=True),
            _button("跳过", action("skip_menu")),
        ))
        if status == "EXECUTABLE" and pending_action is None:
            body.append(_actions(_button("深度研判", action("deep"))))
    if simulation:
        body.append(_line("SIMULATION · 未执行"))
    return _v5_card(header, body)


def render_inspection(view, card, *, action=None, summary_row=None, notice=None,
                      ai_state="NO_EVENT", review=None):
    daily, h4, geometry, screen = _structure(card)
    market = view.market_state
    stamp = view.source_as_of_ms or view.evaluated_ms
    header = _header(f"{view.symbol} 单币检视", f"{_time(stamp)} UTC+8" if stamp else "行情时间缺失",
                     simulation=view.evidence_lane == "SYNTHETIC")
    body = [_line(_colored(_t(notice), "orange"))] if notice else []
    price = _price(market.mark_price)
    if price:
        body.append(_v4_md(f"**{price}** USDT", text_size="heading-1"))
    basis = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一报价"}.get(market.price_source)
    body.append(_line(_state(view.market_status) + (f" · {basis}" if basis and price else " · 价格缺失")))
    context = card.get("card_context") or {}
    quote_observation = context.get("quote") or {}
    quote = quote_observation.get("values") or {}
    bid, ask = _price(quote.get("bidPrice")), _price(quote.get("askPrice"))
    if bid and ask:
        body.append(_row(_fact("买一", bid), _fact("卖一", ask)))
    frames = (
        ("1D", daily), ("4H", " · ".join(x for x in (REGIME.get(h4), geometry) if x) or None), ("1H", screen),
    )
    present = [(name, _t(value), "grey-950") for name, value in frames if value]
    if present:
        body.append(_tiles(*present))
    absent = [name for name, value in frames if not value]
    if absent:
        body.append(_line("结构暂缺 · " + " / ".join(absent)))
    body.extend(_market_grid(view, card=card, structure=h4))
    if market.volatility_source != "UNAVAILABLE":
        body.append(_line("**波动** · " + _t(market.volatility_label.split(" (", 1)[0])))
    if view.strategy_id == B2_STRATEGY:
        b2 = "B2 趋势 · " + (screen or STATES[view.market_status][1])
    else:
        b2 = "B2 评估未取得"
    if summary_row is not None and summary_row.horizon_candidate_count is not None:
        hz = "研究观察已评估"
        if summary_row.horizon_lanes_active:
            hz += " · " + " / ".join({"INTRADAY": "4–12h", "SWING_SHORT": "24–48h",
                                       "SWING_MEDIUM": "72–120h"}.get(lane, "其他窗口")
                                      for lane in summary_row.horizon_lanes_active)
    else:
        hz = "H3 观察暂不可用"
    body.append(_line(f"**策略适配** · {_t(b2)}\n{hz}"))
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
    body.append(_line("**当前观察重点** · " + (f"{reason}\n" if reason else "") + next_condition))
    body.append(_ai(ai_state, thesis=review[0] if review else None, contrary=review[1] if review else None))

    full = []
    age = quote_observation.get("age_ms")
    if type(age) is int and age >= 0 and bid and ask:
        full.append(f"买卖报价在评估时距采集 {age / 1000:g} 秒")
    if market.atr_1h:
        full.append(f"1H ATR {_metric(market.atr_1h)} USDT")
    if summary_row and summary_row.change_4h_available and summary_row.change_4h_pct is not None:
        full.append(f"已收盘 4H {_t(summary_row.change_4h_pct)}")
    if full:
        body.append(_panel("完整行情与指标", "market_details", _line("\n".join(full))))
    audit = _audit(view, card)
    audit["header"]["title"]["content"] = "数据与审计"
    body.append(audit)
    if action:
        body.append(_actions(_button("刷新行情", action("refresh")),
                             _button("查看结果" if ai_state == "PENDING" else "深度分析",
                                     action("inspection_ai"), primary=True)))
    return _v5_card(header, body)


def render_skip_confirmation(action, *, simulation=False):
    return _v5_card(_header("跳过机会", "选择原因后记录", simulation=simulation), [
        _actions(*(_button(label, action("skip", reason=code)) for code, label in SKIP_REASONS.items())),
        _actions(_button("返回机会", action("candidate"))),
    ])


def render_unavailable_inspection(summary, row, *, action=None, notice=None):
    stamp = summary.as_of_ms
    header = _header(f"{row.symbol} 单币检视", f"{_time(stamp)} UTC+8" if stamp else "行情时间缺失",
                     simulation=summary.evidence_lane == "SYNTHETIC")
    body = [_line(_colored(_t(notice), "orange"))] if notice else []
    body.extend([
        _line(_state(row.disposition) + " · 价格与周期结构缺失"),
        _line("**当前观察重点** · " + _t(row.dominant_blocker_zh or "等待有效行情")
              + "\n待数据发布恢复并重新评估该币种"),
        _line("**策略适配** · B2 与 H3 暂不可评估"),
        _panel("数据与审计", "source_audit",
               _line(f"快照 {summary.summary_id}\n原因 {_t(', '.join(row.raw_reasons))}")),
    ])
    if action:
        body.append(_actions(_button("刷新行情", action("refresh"), primary=True)))
    return _v5_card(header, body)
