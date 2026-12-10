"""Deterministic V6.11 Feishu card renderers."""

from datetime import datetime
from decimal import Decimal
from math import isfinite

from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, GUARDIAN_DISCLAIMER, GuardianAlertV1

from . import v6_ui as ui
from .advisory_types import DELIVERY_LABEL_AI_DISABLED, DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
from .client06_charts import chart, price_levels, scenario_chart
from .exit_math_view import verify_exit_math
from .market_summary_view import (
    SUMMARY_REASON_LABELS,
    translate_summary_reason,
)
from .review_privacy import redact_untrusted_text
from .v6_opportunity_view import UnifiedOpportunityViewV1
from .v6_ui import (
    _GUARDIAN_COPY,
    _GUARDIAN_PROTECTION,
    B2_STRATEGY,
    EXCHANGE_OI_PROVENANCE,
    HARD_BREAK,
    REGIME,
    SIGNAL,
    SIMULATION,
    SKIP_REASONS,
    STATES,
    UTC8,
    _actions,
    _audit_panel,
    _bounded_card,
    _button,
    _escape_v4_text,
    _fingerprint,
    _id,
    _metric,
    _observed_open_interest,
    _observed_quote_spread,
    _parse_decimal,
    _price,
    _raw,
    _regime_label,
    _safe_text,
    _select,
    _state,
    _structure,
    _t,
    _time,
    block,
    display,
)

AI_LABELS = {
    "NO_EVENT": "无绑定研判事件", "UNKNOWN": "状态待核实 · 无已核验回执", "UNAVAILABLE": "暂不可用",
    "DISABLED": "未启用", "AVAILABLE": "通过前置检查", "INELIGIBLE": "当前条件不符",
    "READY": "待研判", "QUEUED": "排队中", "RUNNING": "研判中", "EXPIRED": "请求已到期 · 请刷新",
    "LEGACY": "历史请求缺少消息回执", "PENDING": "研判中", "POLICY_SKIP": "策略跳过", "FAILED": "研判失败 · 可刷新行情",
    "PUBLICATION_INCOMPLETE": "行情发布未完成 · 请刷新",
    "COMPLETE": "已完成 · 已核验", "VERIFIED": "已完成 · 已核验", "HISTORICAL": "历史研判", "STALE": "结果已过期",
    "INVOCATION_UNKNOWN": "调用结果未知", "DELIVERY_PENDING": "回写待发送", "DELIVERED": "原卡已更新",
    "DELIVERY_UNKNOWN": "回写回执未知", "CLICK_FALLBACK": "点击查看已核验结果",
}
OI_SPREAD_NOTE = "OI 为交易所时点基础币数量，价差为买一卖一样本。"
HORIZONS = {"INTRADAY": "4–12h", "SWING_SHORT": "24–48h", "SWING_MEDIUM": "72–120h"}


def _history_frame_label(frame):
    return "15m" if frame == "15m" else frame.upper()


def _history_chart_details(history, *, frame="4h"):
    """Keep every real close; render readable native time anchors outside the crowded axis."""
    points = history.points
    anchors = (points[0], points[(len(points) - 1) // 2], points[-1])
    timeline = ui.row(*(
        f"{label} · {_time(end).split()[0]}{HARD_BREAK}{_time(end, date=False)}"
        for label, (end, _) in zip(("起点", "中段", "终点"), anchors, strict=True)
    ), align=(2,))
    timeline["columns"][1]["elements"][0]["text_align"] = "center"
    return [
        ui.caption(f"{_history_frame_label(frame)} 收盘价走势 · UTC+8", icon="market"),
        chart({
            "type": "line",
            "data": {"values": [
                {"time": _time(end), "close": float(close)} for end, close in points
            ]},
            "xField": "time", "yField": "close",
            "axes": [
                {"orient": "left", "type": "linear", "zero": False},
                {"orient": "bottom", "type": "band", "label": {"visible": False}},
            ],
            "label": {"visible": False},
            "point": {"visible": False},
        }),
        timeline,
    ]


def _opportunity_chart_details(view, history, *, frame):
    details = _history_chart_details(history, frame=frame)
    if frame != "4h":
        return details
    spec = details[1]["chart_spec"]
    levels, valid_geometry = price_levels(view)
    if valid_geometry is None:
        return details
    # Direct labels are tied to exact y values. Reserve one shared entry label,
    # and avoid overlapping labels rather than shifting a financial price line.
    colors = {"risk": "#B74854", "reward": "#23784F", "neutral": "#3D73B7"}
    named = [(label, value, role) for label, value, role in levels
             if label != "参考价" and role in colors and isfinite(float(value))]
    axis_values = [float(price) for _, price in history.points] + [float(price) for _, price, _ in named]
    lo, hi = min(axis_values), max(axis_values)
    inset = (hi - lo) * .08 or abs(hi) * .001
    axis_lo, axis_hi = max(0, lo - inset), hi + inset
    spec["axes"][0].update(min=axis_lo, max=axis_hi, nice=False)
    low, high = _parse_decimal(view.entry_low), _parse_decimal(view.entry_high)
    entry_band = low is not None and high is not None and low < high
    # At 4:3, allow conservative vertical spacing even on narrow clients.
    gap = (axis_hi - axis_lo) * .11
    used = []
    markers = []
    def marker(label, price, role, *, allow_label=True, line=True):
        value = float(price)
        visible = allow_label and all(abs(value - previous) >= gap for previous in used)
        if visible:
            used.append(value)
        text = label
        color = colors[role]
        return {"y": value, "line": {"style": {"stroke": color, "lineDash": [5, 3],
                 "lineWidth": 1.2 if line else 0, "visible": line}},
                "startSymbol": {"visible": False}, "endSymbol": {"visible": False},
                "label": {"visible": visible, "text": text, "position": "end", "confine": True,
                          "style": {"fill": "#FFFFFF", "fontSize": 10},
                          "labelBackground": {"visible": True, "style": {"fill": color, "cornerRadius": 3}}}}
    # TP labels have priority, then stop; entry has at most one label.
    for label, price, role in sorted(named, key=lambda row: (0 if row[2] == "reward" else 1 if row[2] == "risk" else 2, row[1])):
        markers.append(marker(label, price, role, allow_label=role != "neutral" or not entry_band))
    if entry_band:
        spec["markArea"] = {"y": float(low), "y1": float(high),
                            "area": {"style": {"fill": "#477EC4", "fillOpacity": .16}},
                            "label": {"visible": False}}
        markers.append(marker("入场带", (low + high) / 2, "neutral", line=False))
        markers[-1]["label"]["text"] = "入场带"
    spec["markLine"] = markers
    spec["legends"] = {"visible": False}
    details[1]["aspect_ratio"] = "4:3"
    entry = (f"{_price(low)}–{_price(high)}" if entry_band else _price(low or high or view.entry_reference))
    mark_label = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一价"}.get(
        view.market_state.price_source, "快照价")
    # B2: two cohesive neutral surfaces, not separate tiles with nested backgrounds.
    risk_rows = [ui.section("入场与风险", "guard", role="secondary")]
    if entry:
        risk_rows.append(ui.row(ui.colored("入场带", "primary"), f"**{entry}**",
                                weights=(1, 3), align=(1,)))
    risk_rows.append(ui.divider())
    risk = [_fact("止损", ui.colored(f"**{_price(view.hard_stop) or '缺失'}**", "stop"))]
    if _price(view.market_state.mark_price):
        risk.append(_fact(mark_label, f"**{_price(view.market_state.mark_price)}**"))
    risk_rows.append(ui.row(*risk))
    details.append(ui.highlight_group(*risk_rows))
    targets = [(label, price) for label, price, role in named if role == "reward"]
    targets.sort(key=lambda item: (int(item[0][2:]) if item[0].startswith("TP") and item[0][2:].isdigit() else 999, item[0]))
    if targets:
        target_rows = [ui.section("止盈目标", "target", role="gain")]
        cells = [ui.colored(label, "secondary") + HARD_BREAK + ui.colored(f"**{_price(price)}**", "gain")
                 for label, price in targets]
        width = 3 if len(cells) <= 3 and all(len(_price(price)) <= 11 for _, price in targets) else 2
        target_rows.extend(ui.row(*cells[i:i + width]) for i in range(0, len(cells), width))
        details.append(ui.highlight_group(*target_rows))
    return details


def _scenario_r(value):
    if not value:
        return "0"
    if abs(value) < Decimal("0.0005"):
        return f"{value:+.2E}"
    return f"{value:+.3f}".removesuffix("0")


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


# Shared navigation affordances: colors describe destination, never trade direction.
_BUTTON_ICONS = {
    "查看单币": "inspect", "查看详情": "inspect",
    "机会中心": "track", "风控中心": "guard", "返回风控中心": "guard",
    "市场全景": "market", "返回市场全景": "market",
    "决策日志": "audit", "多周期结构": "structure",
    "AI 速评": "ai", "AI研判": "ai", "深度分析": "ai", "深度研判": "ai",
    "查看结果": "ai", "返回列表": "audit", "返回机会": "track",
}
_BUTTON_ROLES = {
    "inspect": "primary", "track": "primary", "guard": "warn",
    "ai": "ai", "market": "secondary", "structure": "primary",
    "audit": "secondary", "refresh": "secondary",
}


def _ai(state, *, thesis=None, contrary=None, title="AI研判", lines=(), plain=False):
    if state not in ("COMPLETE", "HISTORICAL"):
        thesis = contrary = None
    elif not thesis:
        state, contrary = "UNKNOWN", None
    if plain:
        text = (f"{title} · {AI_LABELS[state]}", *lines, thesis, f"反向证据 · {contrary}" if contrary else None)
        return ui.plain_caption("\n".join(redact_untrusted_text(line) for line in text if line),
                                icon="ai", role="ai")
    heading = f"{ui.colored(f'**{title}**', 'ai')} · {AI_LABELS[state]}"
    return ui.caption("  \n".join(filter(None, (heading, *lines, _t(thesis) if thesis else None,
                       f"**反向证据** · {_t(contrary)}" if contrary else None))), icon="ai", role="ai")


def _review_stamp(review):
    return ("更新 " + _time(review[2]),) if review and len(review) > 2 and review[2] is not None else ()


def _automatic_state(advisory):
    if advisory.state == "VERIFIED" and advisory.advisory_id:
        return "COMPLETE"
    if advisory.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        return "DISABLED"
    if advisory.delivery_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY and advisory.rejection_note:
        return "POLICY_SKIP"
    if advisory.state == "FALLBACK":
        if advisory.rejection_note in {"BACKEND_TIMEOUT", "BACKEND_ERROR", "VERIFIER_REJECTED",
                                      "INVALID_PROVIDER_USAGE", "PROVIDER_TOKEN_BUDGET",
                                      "HERMES_SESSION_USAGE_UNKNOWN", "HERMES_SESSION_TOKEN_BUDGET"}:
            return "FAILED"
        # Unqualified fallback covers both post-call failures and pre-call blockers.
        return "UNAVAILABLE"
    return "UNKNOWN"


def render_overview(view, *, action=None, selected=None, ai_state="UNKNOWN", review=None, notice=None,
                    center=False, risk=False, compact_patch_receipts: bool = False, sandbox_canary: bool | None = None):
    """V6 Adaptive Decision Terminal market overview (Mobile Compact), built from published facts only."""
    if sandbox_canary is not None:
        compact_patch_receipts = sandbox_canary
    symbols = view.configured_symbols
    selected = selected if selected in symbols else symbols[0]
    stamp = f"{_time(view.as_of_ms or view.tick_ms)} UTC+8"
    quotes = sum(_price(item.latest_price) is not None for item in view.rows)
    simulation = view.evidence_lane == "SYNTHETIC"
    coverage = f"现价覆盖 {quotes}/{len(symbols)}"
    if simulation:
        coverage = f"{SIMULATION} · {coverage}"

    bias = view.structure_distribution.bias_label if view.valid_fact_count else "结构暂缺"
    bias_role = "gain" if "偏多" in bias else "short" if "偏空" in bias else "warn" if "震荡" in bias or "过渡" in bias else "secondary"
    # Reserve grey for genuinely quiet, fully evaluated no-setup scans.
    if view.source_blocked_count or view.invalid_count:
        header_template = "orange"
    elif view.executable_count or view.watch_count:
        header_template = {"gain": "green", "short": "red", "warn": "orange"}.get(bias_role, "blue")
    elif view.no_setup_count == len(symbols):
        header_template = "grey"
    else:
        header_template = "blue"
    title = ui.header(
        "QUANT · 市场全景",
        f"{stamp} · {coverage}",
        icon="market",
        status=(bias_role, bias),
        template=header_template,
    )
    body = []
    if simulation:
        body.append(ui.caption("模拟行情 · 仅验证布局与交互，不代表实时市场判断", icon="activity", role="warn"))
    if notice:
        body.append(ui.callout(_t(notice), "warn", icon="watch"))

    exceptions = sum((view.source_blocked_count, view.invalid_count, view.missing_or_invalid_count,
                      view.not_evaluated_count))
    body.append({
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [
            ui.compact_metric("可用机会", view.executable_count,
                              "gain" if view.executable_count else "secondary",
                              tinted=bool(view.executable_count)),
            ui.compact_metric("观察机会", view.watch_count,
                              "warn" if view.watch_count else "secondary",
                              tinted=bool(view.watch_count)),
            ui.compact_metric("暂无形态", view.no_setup_count, "secondary"),
        ],
    })
    if exceptions:
        body.append(ui.callout(
            f"异常 {exceptions} · 源阻断 {view.source_blocked_count} · "
            f"信号失效 {view.invalid_count} · 缺失/待评估 {view.missing_or_invalid_count + view.not_evaluated_count}",
            "warn",
            icon="guard",
        ))

    body.append(ui.regime_summary_line(
        view.structure_distribution,
        valid_fact_count=view.valid_fact_count,
        total_symbols=len(symbols),
    ))
    deterministic = _t(view.deterministic_summary or "当前没有可用的确定性市场综述。")
    body.append(ui.caption(deterministic))

    if compact_patch_receipts:
        # Keep the AI result in the same visible location before and after PATCH.
        state = "UNAVAILABLE" if simulation else ("READY" if ai_state == "UNKNOWN" else ai_state)
        body.append(ui.section("AI 市场研判", "ai"))
        body.append(_ai(state, thesis=review[0] if review else None,
                        contrary=review[1] if review else None, title="市场速评",
                        lines=_review_stamp(review)))
        if state == "READY" and action:
            body.append(ui.caption("点击速评后，结果自动回写至此处。"))
            body.append(_actions(_button("AI 速评", action("market_ai"), primary=True, disabled=simulation)))
        elif state == "FAILED":
            body.append(ui.caption("本次研判未通过校验，请使用新的行情卡片重试。"))
        if review and len(review) > 3 and review[3]:
            body.append(ui.panel("完整AI研判", "market_ai_details", ui.caption(_t(review[3])), icon="ai"))

    extended = len(symbols) > 5
    if extended:
        body.append(ui.caption(ui.colored("币种 / 状态 · 现价 / 费率", "secondary")))
    else:
        body.append(ui.row(*(ui.colored(label, "secondary") for label in ("币种", "现价", "状态")),
                           weights=(5, 4, 4), align=(1, 2)))

    uncovered = {}
    symbol_secondary_lines = []
    for item in view.rows:
        symbol = item.symbol.removesuffix("USDT")
        if extended and not item.card_id and item.latest_price is None and item.funding_rate is None:
            uncovered.setdefault(item.disposition, []).append(symbol)
            continue
        structure = item.structure_label if item.structure_bucket != "UNAVAILABLE" else None
        if not structure or "1D" not in structure:
            daily = {"ABOVE_EMA": "1D > EMA", "AT_OR_BELOW_EMA": "1D ≤ EMA"}.get(item.daily_tone)
            structure = " · ".join(value for value in (daily, structure) if value)
        change = f"4H {item.change_4h_pct}" if item.change_4h_available and item.change_4h_pct is not None else None
        price = _price(item.latest_price)
        reason = item.dominant_blocker_zh
        if item.disposition == "NO_SETUP" and reason == "暂无有效形态":
            reason = None
        direction = ({"LONG": "做多", "SHORT": "做空"}.get(item.direction)
                     if item.disposition in ("EXECUTABLE", "WATCH") else None)
        symbol_label = f"**{symbol}**" + (f" {direction}" if direction else "")
        detail = " · ".join(value for value in (
            _t(reason) if reason else None,
            _t(structure) if structure else None,
            _t(change) if change else None,
        ) if value)
        icon = ui.trend_icon(item.direction, item.disposition)
        if extended:
            quote = f"**{price}**" if price else "—"
            if price or item.funding_rate:
                quote += f" · {ui.colored(_t(item.funding_rate) if item.funding_rate else '—', 'secondary')}"
            label = f"{symbol_label} · {_state(item.disposition)} · {quote}"
            if detail:
                label += HARD_BREAK + ui.colored(detail, "secondary")
            body.append(ui.caption(label))
        else:
            line = ui.row(symbol_label, f"**{price}**" if price else "—", _state(item.disposition),
                          weights=(5, 4, 4), align=(1, 2))
            if icon:
                line["columns"][0]["elements"][0]["icon"] = icon
            body.append(line)
            sec_bits = [
                f"费率 {_t(item.funding_rate)}" if item.funding_rate else None,
                detail or None,
            ]
            if any(sec_bits):
                symbol_secondary_lines.append(f"**{symbol}** · " + " · ".join(filter(None, sec_bits)))
    if uncovered:
        body.append(ui.caption("  \n".join(
            f"{_state(state)} · {_t('、'.join(names))}" for state, names in uncovered.items()
        )))

    if action:
        body.append(_actions(
            _select([(s, s.removesuffix("USDT")) for s in symbols], selected, action("select"),
                    disabled=simulation),
            _button("查看单币", action("inspect"), primary=True, disabled=simulation),
            weights=(1, 1),
        ))
        secondary_btns = [
            _button("刷新行情", action("refresh"), icon="refresh", disabled=simulation),
        ]
        if not compact_patch_receipts:
            secondary_btns.append(_button("AI 速评", action("market_ai"), disabled=simulation))
        if center and not simulation:
            modules = [_button("机会中心", action("center"), icon="track")]
            if risk:
                modules.append(_button("风控中心", action("risk"), icon="guard"))
            body.append(_actions(*modules, weights=tuple(1 for _ in modules)))
        body.append(_actions(*secondary_btns))

    if not compact_patch_receipts and (action or review or ai_state != "UNKNOWN"):
        ai_state = "UNAVAILABLE" if simulation else ai_state
        body.append(_ai(ai_state, thesis=review[0] if review else None,
                        contrary=review[1] if review else None, title="手动 AI 速评",
                        lines=_review_stamp(review)))
        if review and len(review) > 3 and review[3]:
            body.append(ui.panel("完整AI研判", "market_ai_details", ui.caption(_t(review[3])), icon="ai"))

    strategy_panel_elements = [
        ui.section("市场体制", "market"),
        *ui.market_structure_rows(view.structure_distribution),
        ui.section("策略机会矩阵", "activity"),
        *ui.strategy_horizon_matrix(view),
        ui.caption("确定性汇总 · AI 自动市场摘要当前未启用；不以模拟内容代替模型研判。"),
    ]
    body.append(ui.panel("策略矩阵与体制明细", "strategy_matrix", *strategy_panel_elements, icon="activity"))

    fields = (
        ("OI（基础币）", lambda item: _compact_oi(
            item.observed_oi_base or (item.oi_base if item.oi_provenance == EXCHANGE_OI_PROVENANCE else None),
            item.symbol.removesuffix("USDT"),
        )),
        ("价差", lambda item: _metric(item.observed_spread_usdt)
         if item.observed_spread_usdt is not None else None),
        ("4H ATR", lambda item: (_raw(item.atr_4h) if extended else _metric(item.atr_4h))
         if item.atr_4h is not None else None),
    )
    projected = [(name, tuple(project(item) for item in view.rows)) for name, project in fields]
    covered = [(name, values) for name, values in projected if any(values)]
    coverage_line = " · ".join(
        f"{name} {sum(value is not None for value in values)}/{len(symbols)}" for name, values in projected
    )
    metrics_body = [ui.caption(f"覆盖 {coverage_line} · — 缺测")]
    if covered:
        metric_rows = []
        for index, symbol in enumerate(symbols):
            values = [column[index] for _, column in covered]
            if any(values):
                metric_rows.append((symbol.removesuffix("USDT"), *(value or "—" for value in values)))
        partial_coverage = any(
            0 < sum(value is not None for value in values) < len(symbols)
            for _, values in covered
        )
        if not extended and partial_coverage:
            metrics_body.extend(ui.compact_market_table(
                ("币种", *(name for name, _ in covered)), metric_rows,
                weights=(3, *(4 for _ in covered)), align=range(1, len(covered) + 1),
            ))
        else:
            headings = " / ".join(name for name, _ in covered)
            metrics_body[0]["content"] += HARD_BREAK + HARD_BREAK.join((
                f"**币种 · {headings}**",
                *(f"**{symbol}** · " + " / ".join(values) for symbol, *values in metric_rows),
            ))
    if symbol_secondary_lines:
        metrics_body.append(ui.caption("**费率与结构明细**" + HARD_BREAK + HARD_BREAK.join(symbol_secondary_lines)))
    body.append(ui.panel("市场指标详情", "market_metrics", *metrics_body, icon="market"))

    basis = {"B2_ONLY": "仅基础策略覆盖", "MULTI_HORIZON_PARTIAL": "研究观察部分覆盖",
             "MULTI_HORIZON_COMPLETE": "研究观察已覆盖"}[view.horizon_counts.coverage_status]
    audit = [
        f"全景快照 {_id(view.summary_id)}", f"发布 {_id(view.source_publication_sha256)}",
        f"配置 {_id(view.config_sha256)}", f"币种集合 {_id(view.universe_digest)}",
        f"扫描 {view.source_scan_id or '缺失'} · UTC 毫秒 快照 {view.as_of_ms or '缺失'} · 截止 {view.tick_ms}",
        f"覆盖 {view.coverage_status} · {basis} · {view.evidence_lane}", OI_SPREAD_NOTE,
    ]
    if extended:
        audit.append("币种状态 · " + " / ".join(
            f"{item.symbol.removesuffix('USDT')}:{item.disposition}" for item in view.rows
        ))
        if view.rows:
            sample = view.rows[0]
            audit.append("原始数值核验 · " + " · ".join((
                f"价格 {_raw(sample.latest_price)}",
                f"OI {_raw(sample.observed_oi_base or sample.oi_base)}",
                f"价差 {_raw(sample.observed_spread_usdt)}",
                f"4H ATR {_raw(sample.atr_4h)}",
            )))
    else:
        for item in view.rows:
            audit.append(" · ".join(filter(None, (
                item.symbol, item.disposition, _id(item.card_id) if item.card_id else "",
                _t(item.price_source) if item.price_source else None,
            ))))
    body.append(_audit_panel((
        ("策略", "基础趋势 · " + basis), ("快照", stamp),
        ("来源", "已绑定行情发布" if view.source_publication_sha256 else "缺失"),
        ("模式", SIMULATION if simulation else "行情快照 · 只读"),
        ("覆盖", f"行情 {quotes}/{len(symbols)} · 有效评估 {view.valid_fact_count}/{len(symbols)}"),
        ("指纹", _fingerprint(view.source_publication_sha256 or view.summary_id)),
    ), audit, nested_evidence=False))
    return _bounded_card(title, body)


def _reason(view):
    return "、".join(dict.fromkeys(translate_summary_reason(reason) for reason in view.reasons[:3]))


def _market_grid(view, *, card, structure, compact=False):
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
    if not compact:
        data.insert(0, ("4H 方向", _regime_label(structure)))
    missing = [name for name, value in data if not value]
    if compact:
        data = [(name, value) for name, value in data if value]
    rows = [
        ui.row(*(_fact(name, value or "缺失") for name, value in data[start:start + 2]))
        for start in range(0, len(data), 2) if any(value for _, value in data[start:start + 2])
    ]
    if compact and missing:
        gap = "、".join(missing) if data else "ATR、费率、止损比、OI 与价差"
        rows.append(ui.caption(ui.colored(f"指标待补 · {gap}", "secondary")))
    return [ui.highlight_group(*rows)] if compact and rows else rows


def _audit(view, card, *, additional=(), details=(), title="数据与审计"):
    market = view.market_state
    receipt = card.get("evaluation_receipt") or {}
    plan = card.get("plan") or {}
    reasons = " / ".join(_audit_reason(code) for code in view.reasons)
    stamp = view.source_as_of_ms or view.evaluated_ms
    source = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一"}.get(market.price_source)
    present = [label for label, raw in (
        ("价格", market.mark_price), ("费率", market.funding_rate), ("ATR", market.atr_4h),
        ("OI", market.oi_base), ("价差", market.spread_usdt),
    ) if raw is not None]
    funding = plan.get("funding") or {}
    costs = [f"{label} {_raw(raw)}" for label, raw in (
        ("单边费率", plan.get("fee_rate_each_side")), ("单边滑点 bps", plan.get("slippage_bps_each_side")),
        ("压力止损成交", plan.get("expected_stop_stress_fill")),
        ("资金费压力成本/基础币", funding.get("stress_cost_usdt_per_base")),
    ) if raw is not None]
    fields = (
        ("策略", ("基础趋势" if view.strategy_id == B2_STRATEGY else _t(view.strategy_id))
         + (f" · {_t(view.strategy_version)}" if view.strategy_version else "")),
        ("快照", f"{_time(stamp)} UTC+8" if stamp else "缺失"),
        ("来源", " · ".join(filter(None, ("行情发布" if view.source_publication_sha256 else None, source))) or "缺失"),
        ("模式", SIMULATION if view.evidence_lane == "SYNTHETIC" else "行情快照 · 只读"),
        ("覆盖", " / ".join(present) or "行情指标缺失"),
        ("指纹", _fingerprint(view.source_publication_sha256 or view.card_id)),
    )
    return _audit_panel(fields, (
        f"卡片 {_id(view.card_id)} · 修订 {view.revision or '快照'}",
        f"发布 {_id(view.source_publication_sha256)} · {_t(view.raw_evidence)} · {_t(receipt.get('source_origin') or '')}",
        f"来源谱系 {_id(receipt.get('source_lineage'))}",
        (f"扫描 {receipt.get('source_scan_id') or '缺失'} · UTC 毫秒 发布 {view.source_as_of_ms or '缺失'} · "
         f"截止 {receipt.get('bar_cutoff_venue_ms') or '缺失'} · 评估 {view.evaluated_ms or '缺失'}"),
        f"机会 {_id(view.candidate_id)} · 事件 {_id(view.episode_id)}",
        f"原始原因 {reasons or '无'}",
        f"{_t(market.quote_provenance)} · 价格源 {_t(market.price_source)} · 费率源 {_t(market.funding_provenance)}",
        f"4H ATR {_raw(market.atr_4h)} · 1H ATR {_raw(market.atr_1h)} · ATR 源 {_t(market.atr_source)}",
        f"ATR 指纹 {_id(market.atr_source_sha)}" if market.atr_source_sha else "",
        (f"快照价 {_raw(market.mark_price)} · 费率 {_t(market.funding_rate or '缺失')} · "
         f"OI {_raw(market.oi_base)} · 价差 {_raw(market.spread_usdt)}"),
        (f"{_t(view.strategy_id)} · 版本 {_t(view.strategy_version or '缺失')} · "
         f"计划 {_t(plan.get('schema') or '缺失')} · 下单关闭"),
        " · ".join(costs), OI_SPREAD_NOTE, *additional,
    ), details=details, title=title)


def _price_geometry(view):
    levels, visual = price_levels(view)
    if not levels:
        return []
    if visual is None:
        return [ui.caption("计划价位图暂不可用 · 原值见完整证据")]
    basis = {"FILL": "模型入场", "BAND": "区间保守侧"}.get(view.entry_kind, "计划参考")
    return [
        ui.caption(f"**相对价位 · USDT** · 0 = {_price(view.entry_reference)}（{basis}）  \n"
                   "向右为价格上涨 · 红 止损 / 绿 目标 / 蓝 快照"),
        visual,
    ]


def render_opportunity(view, card, *, action=None, ai_state=None, notice=None, pending_action=None,
                       manual_eligibility=None, watch_eligibility=None, workspace=False, history=None,
                       history_frames=None, history_tf="4h", history_expanded=False):
    daily, h4, geometry, screen = _structure(card)
    status = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
    direction = {"LONG": "做多", "SHORT": "做空"}.get(view.direction)
    simulation = view.evidence_lane == "SYNTHETIC"
    strategy = screen or ("趋势策略" if view.strategy_id == B2_STRATEGY else "策略机会")
    plan = card.get("plan") or {}
    conditions = card.get("policy") or {}
    hold = (plan.get("funding") or {}).get("holding_horizon_hours", conditions.get("holding_hours"))
    horizon = {"INTRADAY": "日内", "SWING_SHORT": "短波段", "SWING_MEDIUM": "中波段"}.get(view.horizon_lane)
    if view.strategy_id == B2_STRATEGY:
        horizon = horizon or "日内"
    if view.strategy_id == B2_STRATEGY and type(hold) is int and hold > 0:
        horizon = f"{horizon} / 持仓上限 {hold}h"
    show_direction = direction is not None and status in ("EXECUTABLE", "WATCH") and not view.is_terminal
    if status == "EXECUTABLE":
        header_template = "green" if view.direction == "LONG" else "red" if view.direction == "SHORT" else "grey"
    else:
        header_template = {
            "WATCH": "orange", "INVALID": "red", "EXPIRED": "orange",
            "NO_SETUP": "grey", "SOURCE_BLOCKED": "red", "NOT_EVALUATED": "grey",
        }.get(status, "grey")
    direction_tags = (
        (("gain" if view.direction == "LONG" else "short", direction),)
        if show_direction else ()
    )
    title = ui.header(
        view.symbol,
        " · ".join(filter(None, (strategy, horizon))),
        icon=ui.trend_icon(view.direction, status) if show_direction else None,
        status=STATES[status],
        tags=direction_tags,
        template=header_template,
    )
    stamp = f"{_time(view.evaluated_ms)} UTC+8" if view.evaluated_ms else "评估时间缺失"
    expires = f"到期 {_time(view.expires_at_ms)}" if view.expires_at_ms else None
    current = _price(view.market_state.mark_price)
    body = [ui.caption(" · ".join(filter(None, (SIMULATION if simulation else None, stamp, expires))),
                        icon="activity", role="secondary")]
    if notice:
        body.append(ui.callout(_t(notice), "warn", icon="watch"))
    if view.is_terminal:
        body.append(ui.callout(_reason(view) or STATES[status][1],
                               "warn" if status == "EXPIRED" else "stop", icon="guard"))
        if current:
            body.append(ui.full_width_metric("评估价格 (USDT)", current, "primary", icon="market"))
        body.append(ui.caption("等待新信号K线收盘"))
        body.append(_audit(view, card))
        return _bounded_card(title, body)

    # Direction conflict / eligibility warning first before prices and targets.
    opposing = (view.direction, h4) in (("LONG", "DOWN"), ("SHORT", "UP"))
    if opposing:
        body.append(ui.callout(f"方向冲突 · 4H结构与计划相反（{REGIME[h4]}）", "warn", icon="guard"))

    reference = _price(view.entry_reference)
    low, high = _price(view.entry_low), _price(view.entry_high)
    entry = f"{low}–{high}" if view.is_entry_band and low and high else reference
    if view.is_entry_band and low and high and len(entry) > 24:
        entry_display = f"下沿 {low}  \n上沿 {high}"
    else:
        entry_display = entry
    entry_basis = {"FILL": "模型入场", "BAND": "区间保守侧", "REFERENCE": "计划参考"}.get(view.entry_kind, "计划参考")
    if plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1":
        entry_basis = "演示参考"
    if not entry_display and view.market_status == "WATCH":
        entry_display = "待建立"
    mark_label = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一报价"}.get(
        view.market_state.price_source, "快照价格"
    )
    fractions = {target.label: target.exit_fraction for target in view.targets if target.exit_fraction is not None}
    math = verify_exit_math(plan, view.direction, fractions, simulation=simulation)
    pair_by_label = {label: (gross, net) for label, gross, net in math.targets}
    show_r = any(target.net_r is not None for target in view.targets)
    stop = _price(view.hard_stop)
    tp1_r = pair_by_label.get("TP1")
    tp1 = next((target for target in view.targets if target.label == "TP1"), None)
    tp1_price = _price(tp1.price) if tp1 else None
    invalidation = _price(view.invalidation_price)
    stop_value = stop or invalidation or "未建立"
    stop_role = "stop" if stop else "warn" if invalidation else "secondary"
    stop_detail = _t(view.stop_distance_pct) if stop and view.stop_distance_pct else (
        "结构失效位" if invalidation and not stop else None
    )
    tp1_detail = " · ".join(filter(None, (
        f"{tp1_r[1]:.2f}R" if tp1_r is not None else None,
        ui.fraction_label(tp1.exit_fraction) if tp1 and tp1.exit_fraction is not None else None,
    )))

    # Full-width entry range prevents mid-number line breaks on narrow mobile screens.
    body.append(ui.full_width_metric(
        "计划入场区间 (USDT)", entry_display or "未建立", "primary",
        icon="target", detail=entry_basis, value_size="heading-3",
    ))

    risk_tiles = [
        ui.metric("硬止损", stop_value, stop_role, icon="guard", detail=stop_detail,
                  value_size="heading-2", tinted=(stop_role == "stop")),
    ]
    if tp1_price:
        risk_tiles.append(ui.metric("TP1 目标价", tp1_price, "gain", icon="target",
                                    detail=tp1_detail, value_size="heading-2", tinted=True))
    body.append(ui.metrics(*risk_tiles))

    risk_bits = []
    if view.risk.sizing_status == "OK" and view.risk.quantity is not None:
        risk_bits.append(f"{_metric(view.risk.quantity)} {view.base_asset}")
    if view.risk.effective_risk_budget_usdt is not None:
        risk_bits.append(f"预算 {_metric(view.risk.effective_risk_budget_usdt)} USDT")
    sizing_value = " · ".join(risk_bits) if risk_bits else "无可用预算"
    sizing_detail = "建议仓位与风控预算" if risk_bits else "账户预算暂不可用"
    body.append(ui.metrics(
        ui.compact_metric(f"{mark_label} (USDT)", current or "缺失", "primary"),
        ui.compact_metric("仓位与风险", sizing_value, "primary" if risk_bits else "secondary", detail=sizing_detail),
    ))

    targets = [target for target in view.targets if _price(target.price) is not None]
    plan_detail_elements: list[dict] = []
    if targets:
        full_fractions = tuple(target.exit_fraction for target in view.targets)
        source_fractions = plan.get("partial_exit_fractions")
        if len(targets) != len(view.targets) or (
            plan.get("schema") == "B2_MARKET_PLAN_V1" and (
                not isinstance(source_fractions, (list, tuple))
                or tuple(map(_parse_decimal, source_fractions)) != full_fractions
            )
        ):
            full_fractions = ()
        # TP1 is already the prominent tile. Show every other published
        # target in a full-width line so prices are not squeezed into thirds.
        body.append(ui.section("分批止盈", "allocation"))
        secondary_lines = []
        for target in targets:
            if target.label == "TP1":
                continue
            parts = [f"**{_t(target.label)}**　{ui.colored('**' + _price(target.price) + '**', 'gain')}"]
            if math.verified and target.label in pair_by_label:
                parts.append(f"{pair_by_label[target.label][1]:.2f}R")
            if target.exit_fraction is not None:
                parts.append(ui.fraction_label(target.exit_fraction) if full_fractions else
                             f"来源比例 {ui.fraction_label(target.exit_fraction)}（待核实）")
            secondary_lines.append(" · ".join(parts))
        if secondary_lines:
            body.append(ui.caption(HARD_BREAK.join(secondary_lines)))
        body.extend(ui.allocation_bar(full_fractions))
    if not math.verified and show_r:
        body.append(ui.caption(ui.colored("R 口径未核验", "warn")))
    elif plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1" and math.verified:
        body.append(ui.caption(ui.colored("R 值含演示成本", "secondary")))
    if view.market_status == "WATCH" and (not targets or len(targets) != len(view.targets)):
        body.append(ui.caption("未建立的止盈位待触发后确认"))

    grid = _market_grid(view, card=card, structure=h4, compact=True)
    if grid:
        plan_detail_elements.extend([ui.divider(), ui.section("风控与行情", "guard"), *grid])
    if view.reasons:
        reason_line = ui.caption(f"**{'待确认' if view.market_status == 'WATCH' else '风控提示'}** · {_reason(view)}")
        if view.market_status == "WATCH":
            body.append(reason_line)
        else:
            plan_detail_elements.append(reason_line)

    advisory = view.advisory
    automatic = _automatic_state(advisory)
    # A manual request shadows the result slot only for this response. Its
    # verdict does not establish an automatic run or delivery.
    result_state = ai_state if ai_state is not None else automatic
    if result_state in ("COMPLETE", "HISTORICAL") and (
        advisory.state != "VERIFIED" or not advisory.advisory_id or not advisory.grounded_thesis
    ):
        result_state = "UNKNOWN"
    complete = result_state in ("COMPLETE", "HISTORICAL")
    title_ai = "手动 AI 研判" if ai_state is not None else "自动 AI 研判"
    eligibility = manual_eligibility or ("UNKNOWN" if action and not simulation else "UNAVAILABLE")
    known_tier = advisory.routing_tier if advisory.routing_tier in ("FAST", "STRONG") else None
    provenance_lines = []
    if complete and advisory.generated_utc:
        adv_stamp = datetime.fromisoformat(advisory.generated_utc)
        provenance_lines.append("更新 " + adv_stamp.astimezone(UTC8).strftime("%m-%d %H:%M"))
    if ai_state is None and known_tier:
        provenance_lines.append(f"自动路径 · {known_tier}")
    elif watch_eligibility == "AVAILABLE":
        provenance_lines.append("自动前置 · 结构符合 FAST")
    elif watch_eligibility == "INELIGIBLE":
        provenance_lines.append("自动前置 · 观察条件不符")
    elif ai_state is None and status in ("EXECUTABLE", "WATCH") and automatic == "UNKNOWN":
        provenance_lines.append("自动资格待核实" + (" · 观察阶段仅 FAST" if status == "WATCH" else ""))
    if ai_state is None or result_state == "UNKNOWN":
        manual_tier = " · 仅 FAST" if status == "WATCH" and eligibility == "AVAILABLE" else ""
        provenance_lines.append(f"手动申请 · {AI_LABELS[eligibility]}{manual_tier}")
    if ai_state is not None and complete and known_tier:
        provenance_lines.append(f"手动路径 · {known_tier}")

    inline_ai_lines = () if (simulation and not complete) else tuple(provenance_lines)
    ai_index = len(body)
    ai = {
        "title": title_ai,
        "thesis": advisory.grounded_thesis if complete else None,
        "contrary": next(iter(advisory.contradictory_evidence), None) if complete else None,
        "lines": inline_ai_lines,
    }
    body.append(_ai(result_state, **ai))

    if action and status in ("WATCH", "EXECUTABLE"):
        body.append(_actions(
            _button("关注", action("track"), icon="track", disabled=simulation),
            _button("查看结果" if pending_action else "AI研判",
                    action(pending_action or "fast"), primary=True, icon="ai_white", disabled=simulation),
            _button("跳过", action("skip_menu"), disabled=simulation),
        ))
        if (status == "EXECUTABLE" and pending_action is None
                and (not workspace or eligibility == "AVAILABLE")):
            body.append(_button("深度研判", action("deep"), compact=True, disabled=simulation))


    # Group short, scan-friendly semantic facts into reusable highlighted blocks.
    price_geometry = _price_geometry(view)
    chips = []
    if daily:
        chips.append(ui.fact_chip("1D", _t(daily), "secondary", icon="structure"))
    if h4:
        role = "gain" if h4 == "UP" else "short" if h4 == "DOWN" else "warn"
        chips.append(ui.fact_chip("4H", _t(_regime_label(h4) or h4), role,
                                  icon="long" if h4 == "UP" else "short" if h4 == "DOWN" else "activity"))
    if screen:
        chips.append(ui.fact_chip("1H", _t(screen), "primary", icon="activity"))
    if view.confirmation_line:
        chips.append(ui.fact_chip("15m", f"确认 {_price(view.confirmation_line)}", "secondary", icon="target"))
    horizon_window = HORIZONS.get(view.horizon_lane)
    if horizon_window or view.strategy_id == B2_STRATEGY:
        chips.append(ui.fact_chip("窗口", horizon_window or HORIZONS["INTRADAY"], "secondary", icon="watch"))
    structure_rows = ui.chip_rows(chips)
    if geometry:
        structure_rows.append(ui.caption("4H 结构 · " + _t(geometry)))
    key_levels = []
    if view.market_state.first_obstacle_price:
        key_levels.append(_fact("首道障碍", _price(view.market_state.first_obstacle_price)))
    if view.invalidation_price and view.invalidation_price != view.hard_stop:
        key_levels.append(_fact("结构失效位", _price(view.invalidation_price)))
    if key_levels:
        structure_rows.append(ui.row(*key_levels))
    strategy_details = [ui.divider(), ui.section("多周期结构", "structure"), *structure_rows] if structure_rows else []
    selected_history = history if history_tf == "4h" else (history_frames or {}).get(history_tf)
    receipt = card.get("evaluation_receipt") or {}
    cutoff = receipt.get("bar_cutoff_venue_ms")
    history_details = []
    if history_frames is not None and action is not None:
        history_details.append(_actions(*(_button(
            _history_frame_label(frame), action("history_tf", history_tf=frame),
            primary=frame == history_tf, size="tiny", disabled=simulation,
        ) for frame in ("4h", "1h", "15m"))))
    if (selected_history is not None and selected_history.published_ms == view.source_as_of_ms
            and selected_history.cutoff_ms == cutoff and 6 <= len(selected_history.points) <= 36):
        if simulation:
            history_details.append(ui.caption("模拟行情 · 走势仅用于样式验收"))
        history_details.extend(_opportunity_chart_details(view, selected_history, frame=history_tf))
    else:
        history_details.append(ui.caption(f"{_history_frame_label(history_tf)} 收盘走势待补 · 缺少同一发布的连续行情"))
        if history_tf == "4h":
            history_details.extend(price_geometry)
    panel = ui.panel("结构与走势", "strategy_details", *history_details,
                     *strategy_details, *plan_detail_elements, icon="structure")
    panel["expanded"] = bool(history_expanded)
    body.append(panel)
    audit_panels = []
    if math.targets:
        target_lines = [f"**{label}**　{gross:.2f} / {net:.2f}" for label, gross, net in math.targets]
        outcome_details = [ui.caption(HARD_BREAK.join((_t(math.basis_note), "**目标 R · 毛值 / 净值**", *target_lines)))]
        if math.scenarios:
            scenario_lines = [
                f"**{index}**　{label} · {_scenario_r(gross)} / {_scenario_r(net)}"
                for index, (label, gross, net) in enumerate(math.scenarios, 1)
            ]
            outcome_details.extend((
                ui.caption("**全仓净 R**　统一零点及刻度 · 序号对应下表"), scenario_chart(math.scenarios),
                ui.caption(HARD_BREAK.join(("**全仓情景 · 毛 R / 净 R**", *scenario_lines))),
            ))
        audit_panels.append(ui.panel("分批退出与收益情景", "exit_scenarios", *outcome_details, icon="allocation"))
    full_ai = [(label, tuple(filter(None, values))) for label, values in (
        ("其他反向证据", advisory.contradictory_evidence[1:]), ("不确定性", advisory.uncertainty_notes),
        ("失效情形", advisory.failure_scenarios), ("应对条件", (advisory.conditional_playbook,)),
    ) if complete and any(values)]
    if full_ai:
        detail_lines = [f"**{label}** · " + "；".join(map(_t, values)) for label, values in full_ai]
        audit_panels.insert(0, ui.panel("完整AI研判", "ai_details", ui.caption(HARD_BREAK.join(detail_lines)), icon="ai"))

    def compact_ai():
        # Markdown punctuation can expand severalfold on the wire. The native
        # plain-text component keeps the same verified content without escaping it.
        body[ai_index] = _ai(result_state, **ai, plain=True)
        if full_ai:
            detail_lines = [f"{label} · " + "；".join(map(redact_untrusted_text, values)) for label, values in full_ai]
            detail = ui.plain_caption("\n".join(detail_lines), icon="ai", role="secondary")
            deep = body[-1]
            for index, node in enumerate(deep["elements"]):
                if node.get("element_id") == "ai_details":
                    deep["elements"][index] = ui.panel("完整AI研判", "ai_details", detail, icon="ai")
                    break

    raw_targets = " / ".join(f"{_t(target.label)}: {_raw(target.price)} 净R {_raw(target.net_r)} "
                             f"减仓 {_raw(target.exit_fraction)}" for target in view.targets)
    audit_details = [
        (f"原值入场 {_raw(view.entry_low)}–{_raw(view.entry_high)} · "
         f"参考 {_raw(view.entry_reference)} · 止损 {_raw(view.hard_stop)}"),
        raw_targets, f"单位风险 {_raw(view.unit_stop_loss_usdt)} USDT · AI {_id(advisory.advisory_id)}",
    ]
    if show_r and not math.targets:
        audit_details.append(_t(math.basis_note))
    elif plan.get("schema") == "CLIENT05_ILLUSTRATIVE_COST_V1" and simulation:
        audit_details.append(f"全仓路径假设成本 {_raw(plan.get('illustrative_cost_r'))}R")
    body.append(_audit(view, card, additional=audit_details, details=audit_panels, title="深度详情"))
    return _bounded_card(title, body, compact=compact_ai if complete else None)


def render_inspection(view, card, *, action=None, summary_row=None, history=None, notice=None,
                      ai_state="UNKNOWN", review=None, history_frames=None, history_tf="4h",
                      history_expanded=False):
    daily, h4, geometry, screen = _structure(card)
    market = view.market_state
    stamp = view.source_as_of_ms or view.evaluated_ms
    role, state_label = STATES[view.market_status]
    title = ui.header(f"{view.symbol} · 单币检视", "市场结构与策略资格",
                      icon="inspect", status=(role, state_label),
                      template={"gain": "green", "warn": "orange", "stop": "red"}.get(role, "grey"))
    price = _price(market.mark_price)
    basis = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一报价"}.get(market.price_source)
    stamp_label = f"{_time(stamp)} UTC+8" if stamp else "行情时间缺失"
    status_bits = [_state(view.market_status), stamp_label]
    simulation = view.evidence_lane == "SYNTHETIC"
    if simulation:
        status_bits.insert(1, SIMULATION)
    body = [ui.caption(" · ".join(status_bits), icon="activity", role="secondary")]
    if notice:
        body.append(ui.callout(_t(notice), "warn", icon="watch"))
    body.append(ui.full_width_metric("当前价格 (USDT)", price or "价格缺失",
                                     "primary" if price else "warn", icon="market",
                                     detail=basis or "价格源不可用", value_size="heading-1"))
    context = card.get("card_context") or {}
    quote_observation = context.get("quote") or {}
    quote = quote_observation.get("values") or {}
    bid, ask = _price(quote.get("bidPrice")), _price(quote.get("askPrice"))
    cutoff = (card.get("evaluation_receipt") or {}).get("bar_cutoff_venue_ms")
    history_evidence = ()
    chart_details = []
    if summary_row and summary_row.change_4h_available and summary_row.change_4h_pct is not None:
        body.append(ui.caption("4H 已收盘涨跌 · " + _t(summary_row.change_4h_pct), icon="activity"))
    selected_history = history if history_tf == "4h" else (history_frames or {}).get(history_tf)
    if (selected_history is not None and selected_history.points
            and selected_history.published_ms == view.source_as_of_ms and selected_history.cutoff_ms == cutoff):
        chart_details = _history_chart_details(selected_history, frame=history_tf)
        history_evidence = ("4H 成交K线收盘（UTC 毫秒 / USDT） "
                            + " · ".join(f"{end} / {_raw(close)}" for end, close in selected_history.points),)
        history_evidence = tuple(line.replace("4H", _history_frame_label(history_tf), 1) for line in history_evidence)
    elif history_frames is None:
        body.append(ui.caption("4H 收盘走势待补 · 当前发布缺少连续历史行情", icon="market"))
    else:
        chart_details = [ui.caption(f"{_history_frame_label(history_tf)} 暂无同一发布的连续已收盘行情")]
    frames = (
        ("1D", daily), ("4H", " · ".join(x for x in (_regime_label(h4), geometry) if x) or None),
        ("1H", "待 4H 定向后筛形态" if screen == SIGNAL["REGIME_NOT_DIRECTIONAL"] else screen),
    )
    # Keep the full multi-frame summary on the main card, once only.
    frame_details = []
    if any(value for _, value in frames):
        body.append(ui.section("多周期结构", "structure"))
        for name, value in frames:
            if not value:
                chip = ui.fact_chip(name, "待补", "secondary", icon="structure")
            else:
                role = "gain" if ("偏多" in value or "上行" in value or "UP" in value) else (
                    "stop" if ("偏空" in value or "下行" in value or "DOWN" in value) else "primary")
                icon = "long" if role == "gain" else "short" if role == "stop" else "structure"
                chip = ui.fact_chip(name, _t(value), role, icon=icon)
            # Full width for long Chinese values; no duplicate rows in history panel.
            body.append(ui.metrics(chip))
    else:
        body.append(ui.callout("周期结构待补 · 1D / 4H / 1H", "warn", icon="watch"))
    grid = _market_grid(view, card=card, structure=h4, compact=True)
    if grid:
        frame_details.extend([ui.section("行情指标", "activity"), *grid])
    b2 = "基础趋势评估缺失"
    if view.strategy_id == B2_STRATEGY:
        b2 = "趋势策略 · " + (_t(screen) if screen else STATES[view.market_status][1])
    hz = "H3 影子观察暂不可用"
    if summary_row is not None and summary_row.horizon_candidate_count is not None:
        windows = [HORIZONS[lane] for lane in summary_row.horizon_lanes_active if lane in HORIZONS]
        hz = f"H3 影子观察 · {summary_row.horizon_candidate_count} 项"
        if windows:
            hz += f" · {' / '.join(windows)}"
    frame_details.append(ui.caption(f"策略覆盖 · {b2}", icon="activity"))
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
        next_condition = _next_eval_condition(view)
    body.append(ui.callout("观察条件 · " + (f"{reason} · " if reason else "") + next_condition,
                           "warn" if reason else "primary", icon="watch"))
    ai_state = "UNAVAILABLE" if simulation else ai_state
    ai_details = _ai(ai_state, thesis=review[0] if review else None, contrary=review[1] if review else None,
                     title="手动 AI 研判", lines=_review_stamp(review))

    body.append(_ai(ai_state, title="AI 研判", thesis=review[0] if review else None))
    if action:
        body.append(_actions(_button("刷新行情", action("refresh"), icon="refresh", disabled=simulation),
                             _button("查看结果" if ai_state in ("PENDING", "QUEUED", "RUNNING") else "深度分析",
                                     action("inspection_ai"), primary=True, icon="ai_white", disabled=simulation)))
        body.append(_button("返回市场全景", action("overview"), disabled=simulation))
    full = [hz + " · 仅供研究"]
    details = list(frame_details)
    if bid and ask:
        full.append(f"买一 {bid} · 卖一 {ask}")
    if market.volatility_source != "UNAVAILABLE":
        full.append("波动 · " + _t(market.volatility_label.split(" (", 1)[0]))
    if chart_details and simulation:
        chart_details.insert(0, ui.caption("成交K线 · 模拟验收"))
    if history_frames is not None and action is not None and not simulation:
        chart_details.insert(0, _actions(*(_button(
            _history_frame_label(frame), action("history_tf", history_tf=frame), primary=frame == history_tf,
            size="tiny",
        ) for frame in ("4h", "1h", "15m"))))
    age = quote_observation.get("age_ms")
    if type(age) is int and age >= 0 and bid and ask:
        full.append(f"买卖报价在评估时距采集 {age / 1000:g} 秒")
    if market.atr_1h:
        full.append(f"1H ATR {_metric(market.atr_1h)} USDT")
    if full:
        details.append(ui.caption(HARD_BREAK.join([*full, OI_SPREAD_NOTE])))
    panel = ui.panel("结构与走势", "price_history" if chart_details else "market_details",
                     *chart_details, *details, icon="market")
    panel["expanded"] = bool(history_expanded)
    body.append(panel)
    body.append(_audit(view, card, additional=history_evidence,
                       details=(ui.panel("AI 深度研判", "inspection_ai", ai_details,
                                         *([ui.caption(_t(review[3]))] if review and len(review) > 3 and review[3] else []),
                                         icon="ai"),),
                       title="深度详情"))
    return _bounded_card(title, body)


def render_skip_confirmation(action, *, simulation=False):
    return ui.card(ui.header("跳过机会", "选择原因后记录", icon="watch"), [
        *([ui.caption(SIMULATION)] if simulation else []),
        _actions(*(_button(label, action("skip", reason=code), disabled=simulation) for code, label in SKIP_REASONS.items())),
        _button("返回机会", action("candidate"), compact=True, disabled=simulation),
    ])


def render_unavailable_inspection(summary, row, *, action=None, notice=None):
    stamp = f"{_time(summary.as_of_ms)} UTC+8" if summary.as_of_ms else "行情时间缺失"
    title = ui.header(f"{row.symbol} · 单币检视", "行情与结构待恢复",
                      icon="inspect", status=STATES[row.disposition])
    status = _state(row.disposition)
    simulation = summary.evidence_lane == "SYNTHETIC"
    if simulation:
        status += f" · {SIMULATION}"
    body = [ui.caption(f"{status} · {stamp}", icon="activity", role="secondary")]
    if notice:
        body.append(ui.callout(_t(notice), "warn", icon="watch"))
    body.extend([
        ui.callout("观察条件 · " + _t(row.dominant_blocker_zh or "等待有效行情")
                   + " · 待数据发布恢复并重新评估该币种", "warn", icon="watch"),
        ui.callout("策略覆盖 · 基础趋势与 H3 影子观察暂不可评估", "warn", icon="activity"),
    ])
    if action:
        body.append(_actions(
            _button("刷新行情", action("refresh"), compact=True, icon="refresh", disabled=simulation),
            _button("返回市场全景", action("overview"), compact=True, disabled=simulation),
        ))
    body.append(_audit_panel((
        ("快照", stamp), ("覆盖", "行情与周期结构待补"), ("指纹", _fingerprint(summary.summary_id)),
    ), (f"快照 {_id(summary.summary_id)}", f"发布 {_id(summary.source_publication_sha256)}",
        f"原因 {_t(', '.join(row.raw_reasons))}")))
    return _bounded_card(title, body)


def render_guardian_alert_card(alert: GuardianAlertV1, *, include_private_levels=True, native=False) -> dict:
    """Render a deterministic Position Guardian critical alert directly without LLM."""
    if type(alert) is not GuardianAlertV1:
        raise ValueError("GUARDIAN_ALERT_REQUIRED")
    if alert.delivery_label != DELIVERY_LABEL_NO_LLM or alert.bypass_llm is not True:
        raise ValueError("GUARDIAN_ALERT_MUST_BYPASS_LLM")
    if type(native) is not bool:
        raise ValueError("GUARDIAN_RENDERER_FLAG_INVALID")
    if native:
        return _render_native_guardian_alert(alert, include_private_levels=include_private_levels)
    color = {"CRITICAL": "red", "HIGH": "orange", "WARNING": "yellow"}[alert.severity]
    sym_label = alert.symbol or "PORTFOLIO"
    scope_tag = "OFF_UNIVERSE_POSITION" if alert.is_off_universe else "PORTFOLIO_SCOPE"
    exchange_stops = (
        ", ".join(alert.exchange_observed_stops)
        + (f" ({'/'.join(alert.exchange_observed_order_categories)})" if alert.exchange_observed_order_categories else "")
        if alert.exchange_observed_stops else (
            "VISIBILITY_INCOMPLETE" if alert.protection_status == "PROTECTION_UNKNOWN" else "NONE_OBSERVED"
        )
    )
    levels = (
        (
            f"Mark price: {display(alert.mark_price)} · Liquidation price: {display(alert.liquidation_price)}",
            f"Exchange-observed protective stops (NORMAL/ALGO): {exchange_stops}",
            f"Manual plan stop (separate from exchange): {alert.manual_plan_stop or 'NONE'}",
        ) if include_private_levels else ()
    )
    elements = [
        *block(
            f"Position Guardian · {alert.delivery_label}",
            f"Alert: {alert.alert_type} · Severity: {alert.severity} · Scope: {scope_tag}",
            f"Protection status: {alert.protection_status}",
            *levels,
            f"Reasons: {', '.join(redact_untrusted_text(code) for code in alert.reason_codes)}",
        ),
        {"tag": "note", "elements": [{"tag": "plain_text", "content": (
            f"{alert.delivery_label} · TRADE DISABLED · {GUARDIAN_DISCLAIMER} · {alert.generated_utc}"
        )}]},
    ]
    return {
        "header": {
            "template": color,
            "title": {
                "tag": "plain_text",
                "content": f"{sym_label} · {alert.alert_type} · {alert.delivery_label}",
            },
        },
        "elements": elements,
    }


def _render_native_guardian_alert(alert, *, include_private_levels):
    template, tone, severity = {
        "CRITICAL": ("red", "stop", "紧急"), "HIGH": ("orange", "warn", "高风险"),
        "WARNING": ("yellow", "warn", "预警"),
    }[alert.severity]
    account = "快照状态未随本告警提供"
    reasons = alert.reason_codes
    if alert.alert_type == "VENUE_HALT_OR_STALE_DATA":
        if "ACCOUNT_UNAVAILABLE_LOCKED" in reasons:
            account = "不可用"
            headline, cause = "账户数据不可用", "无法确认持仓与保护性订单。"
        elif "ACCOUNT_STALE" in reasons:
            account = "已过期"
            headline, cause = "账户快照过期", "当前快照无法确认最新持仓与保护性订单。"
        elif "QUOTE_STALE" in reasons:
            headline, cause = "行情报价过期", "实时报价过期，守卫以账户快照标记价评估。"
        elif "VENUE_HALTED" in reasons:
            headline, cause = "交易场所暂停", "上游报告交易场所暂停。"
        else:
            headline, cause = "守卫数据异常", "当前数据无法确认状态。"
        if "VENUE_HALTED" in reasons and headline != "交易场所暂停":
            cause += "上游同时报告交易场所暂停。"
        next_action = "在交易所核对当前状态，待数据恢复后复查。"
    else:
        kind = "MISSING_PROTECTIVE_STOP" if alert.alert_type == "UNPROTECTED_POSITION" else alert.alert_type
        headline, cause, next_action = _GUARDIAN_COPY.get(
            kind, ("状态待核", "收到守卫状态更新。", "核对当前持仓与保护性订单。"),
        )
        if alert.alert_type == "STOP_LOSS_PROXIMITY" and "STOP_LEVEL_BREACHED" in reasons:
            headline, cause = "标记价已触及或越过止损位", "已触及守卫跟踪的止损位或越过该价位。"

    scope = alert.symbol or "账户全局"
    if alert.is_off_universe:
        scope += "（监控币种外）"
    now = datetime.fromisoformat(alert.generated_utc).astimezone(UTC8)
    body = [
        ui.caption(f"{_escape_v4_text(scope)} · {now:%m/%d %H:%M} UTC+8"),
        ui.guardian_callout(f"**{severity}** · {cause}", tone, icon="guard"),
        ui.highlight_strip(f"账户快照 {account} · 保护状态 {_GUARDIAN_PROTECTION[alert.protection_status]}", role=tone, icon="guard"),
        ui.caption(next_action),
        ui.caption(ui.colored("规则告警 · 只读 · 无 AI", "secondary")),
    ]
    details = []
    if include_private_levels:
        levels = [f"{label} {display(value)}" for label, value in (
            ("标记价", alert.mark_price), ("强平价", alert.liquidation_price),
            ("手动计划止损", alert.manual_plan_stop),
        ) if value is not None]
        if alert.exchange_observed_stops:
            stops = " / ".join(display(value) for value in alert.exchange_observed_stops)
            categories = "/".join(_escape_v4_text(value) for value in alert.exchange_observed_order_categories)
            levels.append(f"交易所观测止损 {stops}" + (f"（{categories}）" if categories else ""))
        details.extend(levels)

    safe_reasons = "、".join(_escape_v4_text(code) for code in reasons)
    details.extend((f"原因代码 {safe_reasons or '缺失'}", f"上游告警 `{alert.alert_type}` · `{alert.severity}`",
                    f"保护状态 `{alert.protection_status}` · `{DELIVERY_LABEL_NO_LLM}`"))
    body.append(ui.panel("告警审计", "guardian_audit", ui.caption("  \n".join(details)), icon="audit"))
    return ui.native_card(ui._native_header(f"持仓守卫 · {headline}", template=template, icon="guard"), body)


def _next_eval_condition(view: UnifiedOpportunityViewV1) -> str:
    reason = view.reasons[0] if view.reasons else None
    return {
        "REGIME_NOT_DIRECTIONAL": "等待 4H 方向确立（下一根4H收盘）",
        "ONE_HOUR_TREND_NOT_ALIGNED": "等待 1H 与 4H 趋势对齐",
        "4H_REGIME_PAUSED": "等待 4H 方向恢复",
        "NO_FAMILY_MATCH": "等待新信号K线收盘",
        "NO_SETUP_CLEAN": "等待新信号K线收盘",
    }.get(reason, "等待新信号K线收盘")


def _audit_reason(code: str) -> str:
    # Known enum values are public, even when their length resembles an opaque ID.
    return _safe_text(code, bound_id=code in SUMMARY_REASON_LABELS)
