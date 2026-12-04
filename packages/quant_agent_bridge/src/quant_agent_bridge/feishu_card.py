"""Deterministically render an exact Core card as Simplified Chinese Feishu JSON."""

import hmac
import re
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext

from quant_core.model import encode
from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, GUARDIAN_DISCLAIMER, GuardianAlertV1

from .advisory_policy import (
    ADVISORY_ELIGIBILITY_LABELS,
    ECONOMIC_STATUS_BADGE_LABELS,
    AdvisoryMetadataV1,
    require_advisory_metadata_binding,
)
from .candidate_events import require_event_card_binding
from .context_reader import SYMBOLS, ContextValidationError, validate_query_response
from .event_advisory import (
    DELIVERY_LABEL_FALLBACK, DELIVERY_LABEL_VERIFIED, SUMMARIES, EventAdvisoryV1, EventAdvisoryV2,
)
from .review_privacy import redact_untrusted_text
from .facade import BridgeError, card_evidence, positive_timestamp, source_as_of
from .hermes_adapter import HOME_CHAT, OPEN_ID
from .market_summary_view import (
    MarketSummaryViewV1,
    format_display_price,
    translate_summary_reason,
)
from .review_privacy import stable_id
from .unified_opportunity_view import (
    DEFAULT_CANDIDATE_RENDER_MODE,
    DEFAULT_MAX_ADVISORY_AGE_MS,
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_AI_UNAVAILABLE,
    HORIZON_LABELS,
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    RENDER_MODES,
    UnifiedOpportunityViewV1,
    _format_pct_trim,
    _format_r,
    build_unified_opportunity_view,
    format_tick_decimal,
)

UTC8 = timezone(timedelta(hours=8))
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
UNAVAILABLE = "UNAVAILABLE"
DISPLAY_QUANT = Decimal("0.000001")
_DECIMAL_TEXT_RE = re.compile(r"\A[+-]?\d+(?:\.\d+)?\Z")
_SAFE_CODE_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,96}\Z")
STYLES = {
    "EXECUTABLE": ("green", "行情侧合格候选"),
    "WATCH": ("orange", "重点观察"),
    "INVALID": ("red", "信号已失效"),
    "NO_SETUP": ("grey", "无入场形态"),
    "NOT_EVALUATED": ("blue", "未评估"),
    "SOURCE_BLOCKED": ("blue", "数据受阻"),
}
DAILY = {"ABOVE_EMA": "收盘高于 EMA10", "AT_OR_BELOW_EMA": "收盘不高于 EMA10"}
REGIME = {"UP": "上行", "DOWN": "下行", "RANGE": "震荡", "TRANSITION": "过渡"}
STRUCTURE = {"HIGHER_SWINGS": "高低点抬升", "LOWER_SWINGS": "高低点下移",
             "MIXED_OR_INSUFFICIENT": "结构混合或证据不足"}
DIRECTION = {"LONG": "多", "SHORT": "空"}
SIGNAL = {
    "REGIME_NOT_DIRECTIONAL": "4H 方向不明",
    "ONE_HOUR_TREND_NOT_ALIGNED": "1H 趋势与 4H 方向未对齐",
    "NO_FAMILY_MATCH": "未匹配入场形态",
    "SETUP_FOUND": "识别到候选形态",
    "SIGNAL_K_TOO_OLD_FOR_INDEPENDENT_TRIGGER": "信号 K 线已超过独立触发窗口",
    "TREND_PULLBACK": "趋势回踩",
    "EARLY_CONTINUATION": "早期延续",
}
POOL_KIND = {"EQH": "等高点", "EQL": "等低点", "SWING_PIVOT": "摆动高低点"}
VP_POSITION = {
    "AT_POC": "位于 POC 附近",
    "ABOVE_VAH": "位于价值区上方",
    "BELOW_VAL": "位于价值区下方",
    "UPPER_VA": "位于价值区上半部",
    "LOWER_VA": "位于价值区下半部",
}
QUERY_REASON_LABELS = {
    "CONTEXT_ABSENT": "暂无该卡片对应的雷达 V2 侧车快照（CONTEXT_ABSENT）；仅保留 B2 卡片观测。账户：UNAVAILABLE。",
    "UNVERIFIED_BINDING": "卡片缺少来源时间戳，无法核验雷达 V2 绑定（UNVERIFIED_BINDING）；仅保留 B2 卡片观测。账户：UNAVAILABLE。",
    "CONTEXT_INVALID": "雷达 V2 侧车校验未通过，已忽略（CONTEXT_INVALID）；仅保留 B2 卡片观测。账户：UNAVAILABLE。",
    "SOURCE_UNAVAILABLE": "雷达 V2 侧车来源不可用（SOURCE_UNAVAILABLE）；仅保留 B2 卡片观测。账户：UNAVAILABLE。",
}
CONTEXT_STATUS_LABELS = {"OK": "完整", "PARTIAL": "部分可用", "UNAVAILABLE": "不可用"}
BASIS_LABELS = {
    ("LIVE_PUBLIC", "DURABLE_PUBLICATION"): "持久公开快照（LIVE_PUBLIC / DURABLE_PUBLICATION）",
    ("RESEARCH_OFFLINE", "SYNTHETIC"): "演练合成样本（RESEARCH_OFFLINE / SYNTHETIC）",
}
KNOWN_REASONS = {
    "FLAT_BASELINE": "24小时基线方差为零",
    "INSUFFICIENT_PIVOTS": "已确认摆动点不足",
    "MISSING_TAKER_VOLUME": "缺少主动买量字段",
    "INVALID_TAKER_VOLUME": "主动买量越界或无效",
    "AMBIGUOUS_FUNDING": "同时间存在冲突资金费率",
    "FUNDING_STALE": "资金费率已过期",
    "FUNDING_UNAVAILABLE": "暂无已结算资金费率",
    "NO_SETTLED_FUNDING": "暂无已结算资金费率",
    "OFF_TRIGGER_CLOCK": "未到触发整点周期",
    "INVALID_TICK": "最小变动价位无效",
    "INVALID_VP_PRECISION": "成交分布精度超限",
    "ZERO_VOLUME_WINDOW": "成交量为零，无法计算",
    "POC_AMBIGUOUS": "成交峰值并列",
}
TRIGGER_REASONS = {
    "INDEPENDENT_15M_PENDING": "待独立15m收盘确认",
    "WICK_ONLY_BREAKOUT": "仅影线突破未确认",
    "REVISED_TRIGGER_WITHHELD": "触发K线修订暂缓",
    "TRIGGER_BODY_NOT_CONFIRMED": "触发实体未达标",
    "TRIGGER_DEADLINE_PASSED": "触发窗口已过",
    "TRIGGER_REVISION_CHANGED": "15m触发修订变动",
}
ACTIONABILITY_REASONS = {
    "MARKET_SIDE_ELIGIBLE_GENUINE": "行情侧合格",
    "MARKET_SIDE_ELIGIBLE_SYNTHETIC": "演练行情侧合格",
    "FIVE_MINUTE_ADVERSE_MOMENTUM": "5m反向动量受阻",
    "OUTSIDE_ENTRY_ZONE": "价格不在入场区间",
    "MISSED_NO_CHASE": "错过入场禁追",
    "REFERENCE_DEPTH_INSUFFICIENT": "参考深度不足",
    "QUOTE_DEPTH_INCONSISTENT": "盘口深度不一致",
    "MARK_INDEX_BASIS_LIMIT": "标记/指数基差超限",
    "FIRST_OBSTACLE_ROOM_INSUFFICIENT": "首障碍净空间不足",
    "TP1_AFTER_COST_R_INSUFFICIENT": "TP1 扣费净 R 不足",
}
ACTIONABILITY_STATUS = {
    "EXECUTABLE": "扫描时行情侧合格（EXECUTABLE；非自动下单）",
    "WATCH": "未达合格（WATCH，观察/受阻）",
    "INVALID": "信号已失效（INVALID）",
    "NO_SETUP": "无入场形态（NO_SETUP）",
    "NOT_EVALUATED": "未评估（NOT_EVALUATED）",
    "SOURCE_BLOCKED": "数据受阻（SOURCE_BLOCKED）",
}
TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")


def _safe_text(value, *, bound_id=False):
    if value is None:
        return UNAVAILABLE
    text = str(value)
    if not bound_id:
        text = redact_untrusted_text(text)
    if not text:
        return UNAVAILABLE
    if _SAFE_CODE_RE.fullmatch(text):
        return text
    return escape_feishu_markup(text)


def display(value):
    if value is None:
        return UNAVAILABLE
    text = str(value)
    if _DECIMAL_TEXT_RE.fullmatch(text) and len(text) <= 44:
        return text
    return _safe_text(text)


def utc8(value):
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.isoformat(sep=" ", timespec="milliseconds")


def funding_percent(value):
    if value is None:
        return UNAVAILABLE
    try:
        rate = Decimal(value)
        if rate.is_finite():
            sign, digits, exponent = rate.as_tuple()
            return f"{Decimal((sign, digits, exponent + 2)):f}%"
    except (InvalidOperation, TypeError, ValueError):
        pass
    return UNAVAILABLE


def escape_feishu_markup(text):
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(cleaned) > 64:
        cleaned = cleaned[:63] + "…"
    replacements = (
        ("\\", "\\\\"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("*", "\\*"),
        ("_", "\\_"),
        ("~", "\\~"),
        ("`", "\\`"),
        ("[", "\\["),
        ("]", "\\]"),
        ("(", "\\("),
        (")", "\\)"),
    )
    for src, dst in replacements:
        cleaned = cleaned.replace(src, dst)
    return cleaned


def _trim_fixed(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"-0", ""} else text


def _format_decimal_obj(value: Decimal, *, signed: bool = False) -> str:
    if value == 0:
        return "0"
    quantized = value.quantize(DISPLAY_QUANT, rounding=ROUND_HALF_EVEN)
    if quantized == 0:
        if value > 0:
            return "约正微小值（非零，小于 0.000001）" if signed else "约小于 0.000001（非零）"
        return "约负微小值（非零，绝对值小于 0.000001）"
    prefix = "约 " if quantized != value else ""
    sign_str = "+" if signed and quantized > 0 else ""
    return f"{prefix}{sign_str}{_trim_fixed(quantized)}"


def format_human_decimal(value, *, signed: bool = False) -> str:
    text = str(value)
    prec = max(60, len(text) + 16)
    with localcontext(Context(prec=prec, rounding=ROUND_HALF_EVEN)):
        return _format_decimal_obj(Decimal(text), signed=signed)


def format_human_percent(value, *, signed: bool = True) -> str:
    text = str(value)
    prec = max(60, len(text) + 16)
    with localcontext(Context(prec=prec, rounding=ROUND_HALF_EVEN)):
        rate = Decimal(text)
        sign, digits, exponent = rate.as_tuple()
        assert type(exponent) is int
        pct = Decimal((sign, digits, exponent + 2))
        if pct == 0:
            return "0%"
        quantized = pct.quantize(DISPLAY_QUANT, rounding=ROUND_HALF_EVEN)
        if quantized == 0:
            if pct > 0:
                return "约正微小百分率（非零，小于 0.000001%）"
            return "约负微小百分率（非零，绝对值小于 0.000001%）"
        prefix = "约 " if quantized != pct else ""
        sign_str = "+" if signed and quantized > 0 else ""
        return f"{prefix}{sign_str}{_trim_fixed(quantized)}%"


def format_age_minutes(age_ms) -> str:
    if type(age_ms) is not int or age_ms < 0:
        return "未知"
    with localcontext(Context(prec=60, rounding=ROUND_HALF_EVEN)):
        minutes = Decimal(age_ms) / Decimal(60_000)
        return _format_decimal_obj(minutes)


def _translate_reason(reason: str) -> str:
    if reason in KNOWN_REASONS:
        return KNOWN_REASONS[reason]
    if reason.startswith("FEATURE_WARMUP:"):
        tf = reason.split(":", 1)[1]
        if tf in TIMEFRAMES:
            return f"{tf} 热身不足"
    if reason.startswith("DATA_GAP:"):
        tf = reason.split(":", 1)[1]
        if tf in TIMEFRAMES:
            return tf
    if reason.startswith("INVALID_ATR:"):
        tf = reason.split(":", 1)[1]
        if tf in TIMEFRAMES:
            return f"{tf} ATR 无效"
    return escape_feishu_markup(reason)


def _format_block_issue(blk: dict) -> str:
    status = blk["status"]
    reason = blk["reason"]
    if status == "ZERO_VOLUME_WINDOW":
        return "成交量为零，无法计算"
    if status == "POC_AMBIGUOUS":
        return "成交峰值并列"
    if status == "DATA_GAP":
        if reason.startswith("DATA_GAP:"):
            tf = reason.split(":", 1)[1]
            if tf in TIMEFRAMES:
                return f"K线缺口（{tf}）"
        return f"K线缺口（{_translate_reason(reason)}）"
    if status == "FEATURE_WARMUP":
        if reason.startswith("FEATURE_WARMUP:"):
            tf = reason.split(":", 1)[1]
            if tf in TIMEFRAMES:
                return f"资料不足（{tf} 热身不足）"
        return f"资料不足（{_translate_reason(reason)}）"
    if status == "STALE":
        return f"资料不足（已过期：{_translate_reason(reason)}）"
    return f"资料不足（{_translate_reason(reason)}）"


def _format_pool_side(side_label: str, pools: list[dict]) -> str | None:
    if not pools:
        return None
    top = pools[0]
    kind = POOL_KIND.get(top["pool_kind"], top["pool_kind"])
    price = format_human_decimal(top["level_price"])
    return f"{side_label} {price}（{top['frame']}/{kind}）"


def _format_oi_lag_ok(lag: dict) -> str:
    delta = format_human_decimal(lag["delta_base"], signed=True)
    mins = format_age_minutes(lag["age_ms"])
    return f"{lag['base_asset']} {delta}（事件 {utc8(lag['end_ms'])}，扫描时距观测{mins}分钟）"


def _format_oi_lag_bad(lag: dict) -> str:
    status = lag["status"]
    if status == "UNIT_UNKNOWN":
        return "单位未核实"
    if status == "VOLUME_VIOLATION":
        return "持仓变化超出成交量上界"
    if status == "STALE":
        return f"持仓量已过期（扫描时距观测{format_age_minutes(lag['age_ms'])}分钟）"
    if status == "MISSING":
        return "资料不足（缺少端点观测）"
    if status == "GAP":
        return "持仓序列缺口"
    if status == "NOT_VISIBLE":
        return "扫描时按延迟假设尚未可见"
    return "资料不足（输入异常）"


def radar_v2_lines(query_response: dict):
    ctx = query_response["context"]
    if ctx is None:
        yield QUERY_REASON_LABELS[query_response["reason"]]
        return

    features = ctx["features"]
    regime_blk = features["regime"]
    if regime_blk["status"] == "OK":
        d1_h4 = regime_blk["values"]["regime_1d_4h"]
        d1, h4 = d1_h4.split("|", 1)
        regime_text = f"1日{REGIME[d1.removeprefix('1D_')]} / 4小时{REGIME[h4.removeprefix('4H_')]}"
    else:
        regime_text = f"多周期状态：{_format_block_issue(regime_blk)}"

    pools_blk = features["pools"]
    if pools_blk["status"] == "OK":
        buy = _format_pool_side("上方潜在流动性位", pools_blk["values"]["nearest_buy_side"])
        sell = _format_pool_side("下方", pools_blk["values"]["nearest_sell_side"])
        if buy and sell:
            pools_text = f"{buy}，{sell}；由已确认摆动点估计，非挂单。"
        elif buy:
            pools_text = f"{buy}，下方暂无；由已确认摆动点估计，非挂单。"
        elif sell:
            pools_text = f"上方潜在流动性位暂无，{sell}；由已确认摆动点估计，非挂单。"
        else:
            pools_text = "潜在流动性位：上下方当前均无未突破摆动点；由已确认摆动点估计，非挂单。"
    else:
        pools_text = f"潜在流动性位：{_format_block_issue(pools_blk)}。"
    yield f"{regime_text}。{pools_text}"

    vp7_blk = features["vp7"]
    if vp7_blk["status"] == "OK":
        vals = vp7_blk["values"]
        poc = format_human_decimal(vals["poc"])
        val = format_human_decimal(vals["val"])
        vah = format_human_decimal(vals["vah"])
        pos = VP_POSITION[vals["vp_position"]]
        yield f"7日估算成交分布：POC {poc}，价值区 {val}–{vah}（{pos}）。来自5分钟K线，非逐笔成交。"
    else:
        yield f"7日估算成交分布：{_format_block_issue(vp7_blk)}。"

    act_blk = features["activity"]
    if act_blk["status"] == "OK":
        abs_v = format_human_decimal(act_blk["values"]["absolute"])
        signed_v = format_human_decimal(act_blk["values"]["signed"], signed=True)
        act_text = f"小时主动买卖不平衡绝对值 {abs_v}（净值 {signed_v}）"
    else:
        act_text = f"小时主动买卖不平衡：{_format_block_issue(act_blk)}"

    comp_blk = features["compression"]
    if comp_blk["status"] == "OK":
        z_raw = comp_blk["values"]["z"]
        with localcontext(Context(prec=max(60, len(z_raw) + 16), rounding=ROUND_HALF_EVEN)):
            z_dec = Decimal(z_raw)
        if z_dec > 0:
            comp_desc = "5分钟买卖占比方差低于过去基准"
        elif z_dec < 0:
            comp_desc = "5分钟买卖占比方差高于过去基准"
        else:
            comp_desc = "5分钟买卖占比方差与过去基准接近"
        comp_text = f"{comp_desc}（z={format_human_decimal(z_raw, signed=True)}）"
    else:
        comp_text = f"5分钟买卖占比方差：{_format_block_issue(comp_blk)}"

    flow_blk = features["flow"]
    sweep_suffix = ""
    if flow_blk["status"] == "OK":
        sfp_side = flow_blk["values"]["latest_1h_sfp_side"]
        if sfp_side == "SHORT":
            sweep_suffix = "；已收盘小时线扫过并收回上方水平（形态代理）"
        elif sfp_side == "LONG":
            sweep_suffix = "；已收盘小时线扫过并收回下方水平（形态代理）"
    else:
        sweep_suffix = f"；小时扫荡代理：{_format_block_issue(flow_blk)}"
    yield f"{act_text}；{comp_text}{sweep_suffix}。仅为成交方向代理，无法识别强平。"

    oi_vals = features["oi"]["values"]
    lag5, lag15 = oi_vals["lag5"], oi_vals["lag15"]
    if lag5["status"] == "OK" and lag15["status"] == "OK":
        oi_text = f"持仓量：+5m {_format_oi_lag_ok(lag5)}；+15m {_format_oi_lag_ok(lag15)}。"
    elif lag5["status"] == "OK":
        oi_text = f"持仓量：+5m {_format_oi_lag_ok(lag5)}；+15m {_format_oi_lag_bad(lag15)}。"
    elif lag15["status"] == "OK":
        oi_text = (
            f"持仓量：+5m {_format_oi_lag_bad(lag5)}，主视图仅显示成交流；"
            f"+15m 敏感性对照 {_format_oi_lag_ok(lag15)}。"
        )
    elif lag5["status"] == "UNIT_UNKNOWN" and lag15["status"] == "UNIT_UNKNOWN":
        oi_text = "持仓量：单位未核实，仅显示成交流（+5m 单位未核实；+15m 单位未核实）。"
    else:
        oi_text = (
            f"持仓量：仅显示成交流（+5m {_format_oi_lag_bad(lag5)}；"
            f"+15m {_format_oi_lag_bad(lag15)}）。"
        )

    funding_blk = features["funding"]
    if funding_blk["status"] == "OK":
        rate = format_human_percent(funding_blk["values"]["rate"], signed=True)
        mins = format_age_minutes(funding_blk["values"]["age_ms"])
        funding_text = f"资金费率：已结算 {rate}（结算 {utc8(funding_blk['event_ms'])}，扫描时距观测{mins}分钟）。"
    elif funding_blk["status"] == "DATA_UNAVAILABLE":
        funding_text = "资金费率：暂无已结算数据。"
    else:
        funding_text = f"资金费率：{_format_block_issue(funding_blk)}。"
    yield f"{oi_text}{funding_text}"

    basis_label = BASIS_LABELS[(ctx["namespace"], ctx["basis"])]
    status_label = CONTEXT_STATUS_LABELS[ctx["context_status"]]
    avail_text = utc8(ctx["available_at_ms"]) if ctx["available_at_ms"] is not None else UNAVAILABLE
    scan_age_ms = ctx["as_of_ms"] - ctx["end_ms"]
    yield (
        f"来源：{basis_label}（{status_label}）；数据截至 {utc8(ctx['end_ms'])}，"
        f"可见于 {avail_text}（UTC+8），扫描时数据年龄 {scan_age_ms} ms；当前新鲜度未知。账户：UNAVAILABLE。"
    )


def block(title, *lines):
    return [
        {"tag": "div", "text": {"tag": "lark_md", "content": f"**{title}**"}},
        {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
    ]


def age(observation):
    ms = observation.get("age_ms")
    return f"{ms} ms" if type(ms) is int and ms >= 0 else UNAVAILABLE


def plan_lines(plan, episode):
    side = plan.get("direction") or episode.get("direction")
    yield (
        f"方向：{DIRECTION.get(side, _safe_text(side))} · "
        f"入场：{display(plan.get('entry_low'))} – {display(plan.get('entry_high'))}"
    )
    risk_suffix = (
        f" · 单位风险：{display(plan['unit_stop_loss_usdt'])} USDT"
        if plan.get("unit_stop_loss_usdt") is not None else ""
    )
    yield f"硬止损：{display(plan.get('hard_stop'))}{risk_suffix}"
    targets = {row.get("label"): row for row in plan.get("targets") or () if isinstance(row, dict)}
    for label in ("TP1", "TP2", "TP3"):
        row = targets.get(label, {})
        reason = f" · {_safe_text(row['reason'])}" if row.get("reason") else ""
        yield f"{label}：{display(row.get('price'))} · 净R {display(row.get('net_r'))}{reason}"
    obstacles = plan.get("obstacles") if isinstance(plan.get("obstacles"), dict) else {}
    first = obstacles.get("first") if isinstance(obstacles.get("first"), dict) else {}
    ob_4h = obstacles.get("4h") if isinstance(obstacles.get("4h"), dict) else {}
    ob_1d = obstacles.get("1d") if isinstance(obstacles.get("1d"), dict) else {}
    obs_r = (
        f" · 首障碍净R {display(plan['first_obstacle_after_cost_r'])}"
        if plan.get("first_obstacle_after_cost_r") is not None else ""
    )
    yield (
        f"障碍：首 {display(first.get('price'))}（{_safe_text(first.get('frame'))}） · "
        f"4H {display(ob_4h.get('price'))} / 1D {display(ob_1d.get('price'))}{obs_r}"
    )


def _trigger_text(card, reasons):
    trig = card.get("trigger")
    if isinstance(trig, dict) and trig:
        if "TRIGGER_REVISION_CHANGED" in reasons:
            return "已触发但修订变动（TRIGGER_REVISION_CHANGED）"
        if positive_timestamp(trig.get("end_ms")):
            return f"已确认（{utc8(trig['end_ms'])}）"
        return "已确认（时间 UNAVAILABLE）"
    code = next((reason for reason in reasons if reason in TRIGGER_REASONS), None)
    if code is None:
        return UNAVAILABLE
    text = f"{TRIGGER_REASONS[code]}（{code}）"
    if card.get("watch_proximity_usdt") is not None:
        text += f" · 距确认线 {display(card['watch_proximity_usdt'])}"
    return text


def structure_lines(card):
    features = card.get("features_view") if isinstance(card.get("features_view"), dict) else {}
    daily = features.get("background_1d") if isinstance(features.get("background_1d"), dict) else {}
    four_raw = (
        card.get("current_regime_4h") if isinstance(card.get("current_regime_4h"), dict)
        else features.get("regime_4h")
    )
    four = four_raw if isinstance(four_raw, dict) else {}
    episode = card.get("episode") if isinstance(card.get("episode"), dict) else {}
    plan = card.get("plan") if isinstance(card.get("plan"), dict) else {}
    reasons = [reason for reason in (card.get("reasons") or ()) if isinstance(reason, str)]
    tone, state, structure = daily.get("tone"), four.get("state"), four.get("structure")
    yield f"1D 背景：{DAILY.get(tone, _safe_text(tone))}"
    yield (
        f"4H 状态：{REGIME.get(state, _safe_text(state))} · "
        f"结构：{STRUCTURE.get(structure, _safe_text(structure))}"
    )
    screen = features.get("screen") or episode.get("family")
    yield f"1H 形态：{SIGNAL.get(screen, _safe_text(screen))}"
    yield f"15m 触发：{_trigger_text(card, reasons)}"
    act_parts = [ACTIONABILITY_STATUS[card["market_status"]]]
    act_notes = [f"{ACTIONABILITY_REASONS[r]}（{r}）" for r in reasons if r in ACTIONABILITY_REASONS]
    if act_notes:
        act_parts.append("；".join(act_notes[:2]))
    if plan.get("five_minute_directional_displacement_usdt") is not None:
        act_parts.append(f"5m位移 {display(plan['five_minute_directional_displacement_usdt'])}")
    yield f"5m 可执行性：{' · '.join(act_parts)}"


def _advisory_metadata_lines(meta: AdvisoryMetadataV1):
    badge = ECONOMIC_STATUS_BADGE_LABELS[meta.economic_status]
    eligibility_label = ADVISORY_ELIGIBILITY_LABELS[meta.advisory_eligibility]
    yield (
        f"策略ID：{_safe_text(meta.strategy_id)}@{_safe_text(meta.strategy_version)} · "
        f"周期通道：{_safe_text(meta.horizon_lane)} · 策略版本：v{_safe_text(meta.policy_version)}"
    )
    yield f"辅助资格：{_safe_text(meta.advisory_eligibility)}（{eligibility_label}）"
    yield f"经济性状态：{badge}"
    sizing_frag = ""
    if meta.sizing_status is not None:
        reason = f"/{_safe_text(meta.sizing_reason_code)}" if meta.sizing_reason_code else ""
        sizing_frag = f" · 仓位状态：{_safe_text(meta.sizing_status)}{reason}"
    yield f"风险档位：{_safe_text(meta.risk_profile)}{sizing_frag}"
    if meta.legacy_governance_ceiling is not None:
        yield f"旧版治理上限：{_safe_text(meta.legacy_governance_ceiling)}（保持只读不变）"
    if meta.conflict_tags:
        tags_text = "、".join(_safe_text(tag) for tag in meta.conflict_tags)
        ids_text = "、".join(_safe_text(cid, bound_id=True) for cid in meta.conflicting_opportunity_ids) or UNAVAILABLE
        yield f"冲突标记：{tags_text} · 关联冲突ID：{ids_text}"
    else:
        yield "冲突标记：NONE"
    if meta.conditional_entry or meta.conditional_stop or meta.conditional_targets:
        side = DIRECTION.get(meta.conditional_direction, UNAVAILABLE)
        targets = " · ".join(f"{_safe_text(label)} {display(price)}" for label, price in meta.conditional_targets)
        yield (
            f"条件交易几何：方向 {side} · 入场 {display(meta.conditional_entry_zone)} · "
            f"硬止损 {display(meta.conditional_stop)} · {targets or UNAVAILABLE}"
        )
    else:
        yield "条件交易几何：UNAVAILABLE（未形成完整条件几何）"


def _advisory_metadata_card_b_lines(meta: AdvisoryMetadataV1):
    yield (
        f"Strategy: {_safe_text(meta.strategy_id)}@{_safe_text(meta.strategy_version)} · "
        f"Horizon: {_safe_text(meta.horizon_lane)} · Risk profile: {_safe_text(meta.risk_profile)} · "
        f"Policy: v{_safe_text(meta.policy_version)}"
    )
    yield (
        f"Advisory eligibility: {_safe_text(meta.advisory_eligibility)} · "
        f"Economic status: {_safe_text(meta.economic_status)}"
    )
    if meta.conflict_tags:
        tags = ", ".join(_safe_text(tag) for tag in meta.conflict_tags)
        refs = ", ".join(_safe_text(cid, bound_id=True) for cid in meta.conflicting_opportunity_ids) or "NONE"
        yield f"Conflicts: {tags} · Conflict IDs: {refs}"
    else:
        yield "Conflicts: NONE"
    if meta.conditional_entry or meta.conditional_stop or meta.conditional_targets:
        targets = " · ".join(f"{_safe_text(label)}={display(price)}" for label, price in meta.conditional_targets)
        yield (
            f"Conditional geometry: entry={display(meta.conditional_entry_zone)} · "
            f"stop={display(meta.conditional_stop)} · {targets or UNAVAILABLE}"
        )


def render_card(
    card,
    *,
    market_context=None,
    symbols=SYMBOLS,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
):
    if type(card) is not dict:
        raise BridgeError("INVALID_CARD_SCHEMA")
    try:
        require_advisory_metadata_binding(
            advisory_metadata,
            card=card,
            now_ms=now_ms,
            expected_policy_version=expected_policy_version,
        )
    except ValueError as exc:
        raise BridgeError(str(exc)) from exc
    evidence = card_evidence(card)
    status = card.get("market_status")
    if not isinstance(status, str) or status not in STYLES:
        raise BridgeError("INVALID_CARD_STATUS")
    card_id = card.get("card_id")
    symbol = card.get("symbol")
    if not isinstance(card_id, str) or not card_id or not isinstance(symbol, str) or not symbol:
        raise BridgeError("INVALID_CARD_SCHEMA")
    raw_plan = card.get("plan")
    if raw_plan is not None and type(raw_plan) is not dict:
        raise BridgeError("INVALID_CARD_SCHEMA")
    raw_reasons = card.get("reasons")
    if raw_reasons is not None and not isinstance(raw_reasons, (list, tuple)):
        raise BridgeError("INVALID_CARD_SCHEMA")
    if market_context is not None:
        try:
            validated_context = validate_query_response(market_context, card=card, card_lane=evidence, symbols=symbols)
        except ContextValidationError as exc:
            raise BridgeError("CONTEXT_INVALID") from exc
    else:
        validated_context = None

    color, label = STYLES[status]
    context = card.get("card_context") if isinstance(card.get("card_context"), dict) else {}
    quote, mark, depth = (
        context.get(key) if isinstance(context.get(key), dict) else {}
        for key in ("quote", "mark", "depth")
    )
    prices = quote.get("values") if isinstance(quote.get("values"), dict) else {}
    mark_prices = mark.get("values") if isinstance(mark.get("values"), dict) else {}
    episode = card.get("episode") if isinstance(card.get("episode"), dict) else {}
    evidence_label = ("真实行情 GENUINE" if evidence == "GENUINE"
                      else "演练 SYNTHETIC · NOT_A_REAL_TRADE_SIGNAL")
    account = card.get("account_context_status") or UNAVAILABLE
    account_label = ("账户风控未接入（UNAVAILABLE）" if account == UNAVAILABLE
                     else f"账户上下文：{_safe_text(account)}")
    side = (raw_plan or {}).get("direction") or episode.get("direction")
    side_frag = f" · 方向：{DIRECTION.get(side, _safe_text(side))}" if side else ""
    reasons_text = "、".join(_safe_text(r) for r in (raw_reasons or ())) or UNAVAILABLE

    elements = []
    if evidence == "SYNTHETIC":
        elements.extend(block("演练 SYNTHETIC", "合成样本 · NOT_A_REAL_TRADE_SIGNAL · 非实盘交易信号"))
    if (advisory_metadata is not None
            and advisory_metadata.economic_status == "UNVALIDATED"):
        elements.extend(block(
            "研究候选提示 · UNVALIDATED",
            "该信号来自未完成经济性验证的研究候选（UNVALIDATED）· 仅供个人辅助参考，非实盘验证策略 · TRADE DISABLED",
        ))
    elements.extend(block(
        "速览 · 扫描时观测",
        f"状态：{label}（{status}）{side_frag} · 账户：{_safe_text(account)} · TRADE DISABLED",
        f"买一：{display(prices.get('bidPrice'))} · 卖一：{display(prices.get('askPrice'))}",
        f"标记价：{display(mark_prices.get('markPrice'))} · 资金费率：{funding_percent(mark_prices.get('lastFundingRate'))}",
        f"Core 原因：{reasons_text}",
    ))
    if advisory_metadata is not None:
        elements.extend(block("策略资格与跨周期上下文", *_advisory_metadata_lines(advisory_metadata)))
    if status in {"WATCH", "EXECUTABLE"} and raw_plan is not None:
        elements.extend(block("行情侧计划", *plan_lines(raw_plan, episode)))
    elements.extend(block("多周期结构", *structure_lines(card)))
    if validated_context is not None:
        elements.extend(block("行情雷达 V2 · 扫描时观察", *radar_v2_lines(validated_context)))
    freshness_lines = [
        f"卡片评估时间（UTC+8）：{utc8(card.get('evaluated_ms'))}",
        f"行情数据截至（UTC+8）：{utc8(source_as_of(card))}",
    ]
    if positive_timestamp(episode.get("expires_at_ms")):
        freshness_lines.append(f"候选截止（UTC+8）：{utc8(episode['expires_at_ms'])}")
    freshness_lines.extend([
        f"评估时观测年龄：报价 {age(quote)} · 标记价 {age(mark)} · 深度 {age(depth)}",
        "当前新鲜度／可执行性：UNKNOWN · 需核对最新扫描。",
    ])
    elements.extend(block("时间与新鲜度", *freshness_lines))
    ep_id = card.get("episode_id") or episode.get("episode_id")
    ep_frag = f" · 事件ID：{_safe_text(ep_id, bound_id=ep_id == card.get('episode_id'))}" if isinstance(ep_id, str) and ep_id else ""
    meta_footer = ""
    if advisory_metadata is not None:
        meta_footer = (
            f" · strategy_id={_safe_text(advisory_metadata.strategy_id)}"
            f" · horizon={_safe_text(advisory_metadata.horizon_lane)}"
            f" · advisory_eligibility={_safe_text(advisory_metadata.advisory_eligibility)}"
            f" · economic_status={_safe_text(advisory_metadata.economic_status)}"
            f" · risk_profile={_safe_text(advisory_metadata.risk_profile)}"
        )
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": (
        f"卡片ID：{_safe_text(card_id, bound_id=True)}{ep_frag} · {evidence_label} · {_safe_text(card['evidence'])}\n"
        f"策略：{_safe_text(card.get('strategy'))}{meta_footer} · {account_label} · TRADE DISABLED · 零自动下单 · 请人工核对敞口\n"
        "复核：可 @Azrael 附上方完整卡片ID 查详情/回放/历史分析或发送「记录 NOTE <卡片ID> <备注>」"
    )}]})
    title = f"{_safe_text(symbol)} · {label} · {status}"
    if evidence == "SYNTHETIC":
        title = f"演练 · {title}"
    return {"header": {"template": color, "title": {"tag": "plain_text", "content": title}}, "elements": elements}

def render_event_advisory(event, advisory: EventAdvisoryV1 | None):
    """Render a separate, non-actionable Card B only for an exactly bound advisory."""
    if advisory is None:
        return None
    if (type(advisory) is not EventAdvisoryV1
            or (advisory.event_id, advisory.symbol, advisory.tick_utc, advisory.source_card_id,
                advisory.source_publication_sha256, advisory.core_market_status)
            != (event.event_id, event.symbol, event.tick_utc, event.source_card_id,
                event.source_publication_sha256, event.market_status)):
        raise ValueError("ADVISORY_CARD_BINDING")
    if advisory.verification_status != "VERIFIED":
        return None
    if advisory.grounded_summary != SUMMARIES[event.event_type]:
        raise ValueError("ADVISORY_SUMMARY_BINDING")
    return {
        "header": {"template": "grey", "title": {"tag": "plain_text", "content": f"{event.symbol} · Card B · Advisory"}},
        "elements": [
            *block("Grounded advisory", advisory.grounded_summary),
            *block("Risks and review conditions", *advisory.key_risks, *advisory.invalidation_notes),
            {"tag": "note", "elements": [{"tag": "plain_text", "content": (
                f"Core authority · {event.source_card_id} · {event.market_status} · {event.source_lane}"
            )}]},
        ],
    }


def render_event_cards(card, market_context, event, *, advisory: EventAdvisoryV1 | None = None) -> dict:
    """Compose the RC3 Card A payload and a separate optional Card B."""
    require_event_card_binding(event, card, market_context)
    return {
        "card_a": render_card(card, market_context=market_context, symbols=(event.symbol,)),
        "card_b": render_event_advisory(event, advisory),
    }


def render_event_advisory_v2(
    event,
    advisory: EventAdvisoryV2 | None,
    *,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
):
    """Render a separate, non-actionable Card B for a verified open-language EventAdvisoryV2."""
    require_advisory_metadata_binding(
        advisory_metadata,
        event=event,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
    )
    if advisory is None:
        return None
    if (type(advisory) is not EventAdvisoryV2
            or (advisory.event_id, advisory.symbol, advisory.tick_utc, advisory.source_card_id,
                advisory.source_publication_sha256, advisory.core_market_status)
            != (event.event_id, event.symbol, event.tick_utc, event.source_card_id,
                event.source_publication_sha256, event.market_status)):
        raise ValueError("ADVISORY_V2_CARD_BINDING")
    if advisory.verification_status != "VERIFIED" or advisory.delivery_label != DELIVERY_LABEL_VERIFIED:
        return None
    elements = []
    if advisory_metadata is not None:
        elements.extend(block(
            "Advisory Qualification & Scope (Deterministic Core)",
            *_advisory_metadata_card_b_lines(advisory_metadata),
        ))
    elements.extend(block(f"Grounded critique ({advisory.routing_tier})", advisory.grounded_thesis))
    if advisory.contradictory_evidence:
        elements.extend(block("Contradictory evidence", *advisory.contradictory_evidence))
    if advisory.uncertainty_notes:
        elements.extend(block("Uncertainty", *advisory.uncertainty_notes))
    if advisory.failure_scenarios:
        elements.extend(block("Failure scenarios", *advisory.failure_scenarios))
    elements.extend(block("Conditional review playbook", advisory.conditional_playbook))
    meta_note = ""
    if advisory_metadata is not None:
        meta_note = (
            f" · {advisory_metadata.strategy_id} · {advisory_metadata.horizon_lane} · "
            f"{advisory_metadata.advisory_eligibility} · {advisory_metadata.economic_status} · "
            f"{advisory_metadata.risk_profile}"
        )
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": (
        f"Core authority · {event.source_card_id} · {event.market_status} · {event.source_lane}{meta_note} · "
        f"{advisory.delivery_label} · model={advisory.model_executed}"
    )}]})
    return {
        "header": {
            "template": "grey",
            "title": {"tag": "plain_text", "content": f"{event.symbol} · Card B · Advisory V2 ({advisory.routing_tier})"},
        },
        "elements": elements,
    }


REVIEW_BUTTONS = {
    "details": "详情", "track": "跟踪", "skip": "跳过", "intended_action": "记录行动意向",
}


def review_action_id(payload, *, chat_id, sender_open_id, signing_key):
    """Bind a button to one authenticated principal and chat without exposing either ID."""
    if (type(signing_key) is not bytes or len(signing_key) < 32 or chat_id != HOME_CHAT
            or type(sender_open_id) is not str or OPEN_ID.fullmatch(sender_open_id) is None):
        raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
    return hmac.digest(signing_key, encode(["QUANT_FEISHU_ACTION_V1", chat_id, sender_open_id, payload]).encode(),
                       "sha256").hex()


def with_review_buttons(rendered, card, *, chat_id, sender_open_id, signing_key):
    """Attach opt-in human review actions to the existing deterministic render."""
    episode = card.get("episode")
    if (type(episode) is not dict or card.get("market_status") not in ("WATCH", "EXECUTABLE")
            or not positive_timestamp(episode.get("expires_at_ms"))
            or not positive_timestamp(card.get("evaluated_ms"))
            or card["evaluated_ms"] >= episode["expires_at_ms"]):
        raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")
    binding = {
        "episode_id": stable_id(episode.get("episode_id"), hashed=True),
        "card_id": stable_id(card.get("card_id"), hashed=True),
    }
    actions = []
    for action, label in REVIEW_BUTTONS.items():
        payload = binding | {"action": action}
        action_id = review_action_id(payload, chat_id=chat_id, sender_open_id=sender_open_id,
                                     signing_key=signing_key)
        actions.append({"tag": "button", "text": {"tag": "plain_text", "content": label},
                        "type": "default", "value": payload | {"action_id": action_id}})
    return rendered | {"elements": [*rendered["elements"], {"tag": "action", "actions": actions}]}


def label_deterministic_fallback(card):
    return {
        **card, "elements": [
            *block("Delivery Notice", f"{DELIVERY_LABEL_FALLBACK} · Deterministic Core Card A preserved unchanged."),
            *card["elements"],
        ],
    }


def render_event_cards_v2(
    card,
    market_context,
    event,
    *,
    advisory: EventAdvisoryV2 | None = None,
    delivery_label: str | None = None,
    advisory_note: str | None = None,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
) -> dict:
    """Compose deterministic Card A (labeled on LLM fallback) and optional EventAdvisoryV2 Card B."""
    require_event_card_binding(event, card, market_context)
    require_advisory_metadata_binding(
        advisory_metadata,
        card=card,
        event=event,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
    )
    card_a = render_card(
        card,
        market_context=market_context,
        symbols=(event.symbol,),
        advisory_metadata=advisory_metadata,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
    )
    effective_label = delivery_label or (advisory.delivery_label if advisory is not None else None)
    if effective_label == DELIVERY_LABEL_FALLBACK:
        card_a = label_deterministic_fallback(card_a)
    return {
        "card_a": card_a,
        "card_b": render_event_advisory_v2(
            event,
            advisory,
            advisory_metadata=advisory_metadata,
            now_ms=now_ms,
            expected_policy_version=expected_policy_version,
        ),
        "delivery_label": effective_label,
    }


def render_guardian_alert_card(alert: GuardianAlertV1, *, include_private_levels=True) -> dict:
    """Render a deterministic Position Guardian critical alert directly without LLM."""
    if type(alert) is not GuardianAlertV1:
        raise ValueError("GUARDIAN_ALERT_REQUIRED")
    if alert.delivery_label != DELIVERY_LABEL_NO_LLM or alert.bypass_llm is not True:
        raise ValueError("GUARDIAN_ALERT_MUST_BYPASS_LLM")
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


# ---------------------------------------------------------------------------
# JSON 2.0 V4 Unified Premium Opportunity Renderer (opt-in candidate mode)
# ---------------------------------------------------------------------------

V4_STYLE_COLORS = {
    "cus-0": {"light_mode": "rgba(241,245,249,1)", "dark_mode": "rgba(35,45,53,1)"},
    "cus-1": {"light_mode": "rgba(254,239,240,1)", "dark_mode": "rgba(57,35,40,1)"},
    "cus-2": {"light_mode": "rgba(231,248,240,1)", "dark_mode": "rgba(24,49,41,1)"},
    "cus-3": {"light_mode": "rgba(235,242,255,1)", "dark_mode": "rgba(27,44,65,1)"},
    "cus-4": {"light_mode": "rgba(171,224,202,1)", "dark_mode": "rgba(29,107,79,1)"},
    "cus-5": {"light_mode": "rgba(202,236,222,1)", "dark_mode": "rgba(44,78,68,1)"},
    "cus-6": {"light_mode": "rgba(222,231,240,1)", "dark_mode": "rgba(51,65,85,1)"},
}

UNIFIED_REVIEW_BUTTONS = {
    "track": "跟踪观察",
    "skip": "忽略/跳过",
    "details": "复核详情",
}


def utc8_compact(value) -> str:
    """Format epoch milliseconds as compact UTC+8 timestamp (YYYY/MM/DD HH:MM UTC+8)."""
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.strftime("%Y/%m/%d %H:%M UTC+8")


def utc8_short(value) -> str:
    """Format epoch milliseconds as short footer UTC+8 timestamp (MM/DD HH:MM UTC+8)."""
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.strftime("%m/%d %H:%M UTC+8")


def _escape_v4_text(text: str, *, max_len: int = 800) -> str:
    cleaned = redact_untrusted_text(str(text)).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    for src, dst in (
        ("\\", "\\\\"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("*", "\\*"),
        ("_", "\\_"),
        ("~", "\\~"),
        ("`", "\\`"),
        ("[", "\\["),
        ("]", "\\]"),
        ("(", "\\("),
        (")", "\\)"),
    ):
        cleaned = cleaned.replace(src, dst)
    return cleaned


def _v4_md(content: str, *, text_size: str = "normal", text_align: str = "left") -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_size": text_size,
        "text_align": text_align,
        "margin": "0",
    }


def _v4_kv_row(label: str, value: str, *, value_color: str | None = None, bold_value: bool = False) -> dict:
    rendered_val = f"**{value}**" if bold_value else value
    if value_color:
        rendered_val = f"<font color='{value_color}'>{rendered_val}</font>"
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "0",
                "vertical_spacing": "3px",
                "elements": [_v4_md(f"<font color='grey-600'>{label}</font>", text_size="notation")],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "0",
                "vertical_spacing": "3px",
                "elements": [_v4_md(rendered_val, text_size="notation", text_align="right")],
            },
        ],
    }


def _v4_kpi_column(
    label: str,
    value: str,
    subtitle: str,
    *,
    bg: str,
    value_size: str = "heading-2",
    value_color: str = "grey-950",
    subtitle_color: str = "grey-950",
) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "padding": "8px",
        "vertical_spacing": "3px",
        "elements": [
            _v4_md(f"<font color='grey-600'>{label}</font>", text_size="notation"),
            _v4_md(f"<font color='{value_color}'>**{value}**</font>", text_size=value_size),
            _v4_md(f"<font color='{subtitle_color}'>{subtitle}</font>", text_size="notation"),
        ],
        "background_style": bg,
    }


def _v4_collapsible(title: str, elements: list[dict]) -> dict:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined"},
            "icon_position": "right",
            "icon_expanded_angle": 180,
        },
        "elements": elements,
    }


def _v4_header(view: UnifiedOpportunityViewV1) -> dict:
    status = view.market_status
    if view.is_historical_demo:
        template = "orange" if view.direction == "SHORT" else "turquoise"
    elif status == "INVALID" or view.is_expired:
        template = "red"
    elif status == "NO_SETUP":
        template = "grey"
    elif status in ("NOT_EVALUATED", "SOURCE_BLOCKED"):
        template = "blue"
    elif view.direction == "SHORT":
        template = "carmine" if status == "EXECUTABLE" else "orange"
    elif view.direction == "LONG":
        template = "green" if status == "EXECUTABLE" else "turquoise"
    else:
        template = STYLES[status][0]

    side_part = view.direction if view.direction in ("LONG", "SHORT") else status
    title_prefix = "演练 · " if view.evidence_lane == "SYNTHETIC" else ""
    title = f"{title_prefix}{_safe_text(view.symbol)}  ·  {side_part}"

    horizon_text = HORIZON_LABELS.get(view.horizon_lane or "", view.horizon_lane or "未标注周期")
    sub_parts = ["V4 Unified", horizon_text]
    if view.is_historical_demo:
        sub_parts.append("历史演示")
    elif view.evidence_lane == "SYNTHETIC":
        sub_parts.append("SYNTHETIC 演练")
    elif view.is_terminal:
        sub_parts.append("终态已过期" if view.is_expired else "终态失效")
    else:
        sub_parts.append(STYLES[status][1])

    return {
        "template": template,
        "title": {"tag": "plain_text", "content": title},
        "subtitle": {"tag": "plain_text", "content": " · ".join(sub_parts)},
    }


def _v4_banner(view: UnifiedOpportunityViewV1) -> dict:
    tags: list[str] = []
    if view.is_historical_demo:
        tags.append('<text_tag color="orange">历史已过期</text_tag>')
    elif view.evidence_lane == "SYNTHETIC":
        tags.append('<text_tag color="red">演练 SYNTHETIC</text_tag>')
    elif view.market_status == "INVALID":
        tags.append('<text_tag color="red">已失效 INVALID</text_tag>')
    elif view.is_expired:
        tags.append('<text_tag color="orange">已到期 EXPIRED</text_tag>')
    elif view.market_status == "EXECUTABLE":
        tags.append('<text_tag color="green">行情侧合格 EXECUTABLE</text_tag>')
    elif view.market_status == "WATCH":
        tags.append('<text_tag color="orange">重点观察 WATCH</text_tag>')
    else:
        tags.append(f'<text_tag color="neutral">{_safe_text(view.market_status)}</text_tag>')

    if view.economic_status == "UNVALIDATED":
        tags.append('<text_tag color="orange">经济性未验证 UNVALIDATED</text_tag>')
    elif view.economic_status == "FROZEN_CONTROL":
        tags.append('<text_tag color="blue">冻结对照 FROZEN_CONTROL</text_tag>')
    elif view.economic_status == "ECONOMICALLY_QUALIFIED":
        tags.append('<text_tag color="green">已通过经济性验证</text_tag>')

    if view.advisory_eligibility == "ADVISORY_ELIGIBLE":
        tags.append('<text_tag color="blue">ADVISORY_ELIGIBLE</text_tag>')
    elif view.advisory_eligibility == "ENGINEERING_QUALIFIED":
        tags.append('<text_tag color="neutral">ENGINEERING_QUALIFIED</text_tag>')

    if view.advisory.state == "FALLBACK":
        if view.advisory.delivery_label == DELIVERY_LABEL_AI_UNAVAILABLE:
            tags.append('<text_tag color="orange">AI 暂不可用 AI_UNAVAILABLE</text_tag>')
        else:
            tags.append('<text_tag color="orange">确定性降级 FALLBACK</text_tag>')
    elif view.advisory.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        tags.append('<text_tag color="neutral">AI 已关闭 AI_DISABLED</text_tag>')

    for conflict in view.conflict_tags:
        tags.append(f'<text_tag color="red">{_safe_text(conflict)}</text_tag>')

    second_line_parts = [f"状态：{_safe_text(view.market_status)}", "TRADE=DISABLED"]
    if view.is_historical_demo:
        second_line_parts.append("非实时信号 · 禁止状态写入")
    elif view.is_terminal:
        second_line_parts.append("终态不可复活")
    if view.risk.sizing_status != "OK":
        reason = f"（{_safe_text(view.risk.sizing_reason_code)}）" if view.risk.sizing_reason_code else ""
        second_line_parts.append(f"仓位未分配{reason}")
    if view.advisory.state == "FALLBACK":
        second_line_parts.append(view.advisory.delivery_label)
    elif view.advisory.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        second_line_parts.append(DELIVERY_LABEL_AI_DISABLED)

    content = " ".join(tags) + "\n" + " · ".join(second_line_parts)
    return _v4_md(content, text_size="notation")


def _v4_market_state_row(view: UnifiedOpportunityViewV1) -> dict:
    ms = view.market_state
    vol_title = (
        "波动率(Router V2)"
        if ms.volatility_source == "ROUTER_V2"
        else ("流方差代理" if ms.volatility_source == "TAKER_FLOW_VARIANCE_PROXY" else "波动率")
    )
    liq_title = "流动性(Router V2)" if ms.liquidity_source == "ROUTER_V2" else "盘口/流动性"
    cols = (
        ("市场结构", ms.structure_label, ms.structure_color),
        (vol_title, ms.volatility_label, "grey-950"),
        (liq_title, ms.orderbook_label, "grey-950"),
    )
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "6px",
                "vertical_spacing": "2px",
                "elements": [
                    _v4_md(f"<font color='grey-600'>{title}</font>", text_size="notation"),
                    _v4_md(f"<font color='{color}'>**{escape_feishu_markup(val)}**</font>", text_size="normal"),
                ],
                "background_style": "cus-0",
            }
            for title, val, color in cols
        ],
    }


def _v4_entry_stop_row(view: UnifiedOpportunityViewV1) -> dict:
    if view.entry_kind == "FILL" and view.entry_reference is not None:
        entry_label = "成交入场价"
        entry_val = format_tick_decimal(view.entry_reference)
        entry_sub = (
            f"{view.quote_asset} · 区间 {format_tick_decimal(view.entry_low)}–{format_tick_decimal(view.entry_high)}"
            if view.is_entry_band else f"{view.quote_asset} · 实际入场"
        )
        entry_size = "heading-1"
    elif view.is_entry_band:
        entry_label = "允许入场区间"
        entry_val = f"{format_tick_decimal(view.entry_low)}–{format_tick_decimal(view.entry_high)}"
        entry_sub = f"{view.quote_asset} · 参考 {format_tick_decimal(view.entry_reference)}"
        entry_size = "heading-2"
    elif view.entry_reference is not None:
        entry_label = "参考入场价"
        entry_val = format_tick_decimal(view.entry_reference)
        entry_sub = f"{view.quote_asset} · 非成交价"
        entry_size = "heading-1"
    else:
        entry_label = "参考入场价"
        entry_val = "未提供"
        entry_sub = view.quote_asset
        entry_size = "heading-2"

    if view.stop_semantics == "DISTINCT_HARD_STOP_AND_INVALIDATION" and view.hard_stop is not None:
        stop_label = "硬止损（与失效位区分）"
        stop_val = format_tick_decimal(view.hard_stop)
        dist = view.stop_distance_pct or "未计算"
        stop_sub = f"{dist} · 失效 {format_tick_decimal(view.invalidation_price)}"
    elif view.stop_semantics == "SAME_LEVEL_INVALIDATION_AS_HARD_STOP" and view.hard_stop is not None:
        stop_label = "硬止损 / 失效同位"
        stop_val = format_tick_decimal(view.hard_stop)
        stop_sub = f"{view.stop_distance_pct or '距离未计算'} · 同位语义"
    elif view.hard_stop is not None:
        stop_label = "硬止损"
        stop_val = format_tick_decimal(view.hard_stop)
        stop_sub = view.stop_distance_pct or "距离未计算"
    elif view.invalidation_price is not None:
        stop_label = "结构失效位"
        stop_val = format_tick_decimal(view.invalidation_price)
        stop_sub = view.stop_distance_pct or "距离未计算"
    else:
        stop_label = "硬止损 / 结构失效"
        stop_val = "未提供"
        stop_sub = "UNAVAILABLE"

    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_kpi_column(entry_label, entry_val, entry_sub, bg="cus-0", value_size=entry_size),
            _v4_kpi_column(
                stop_label, stop_val, stop_sub, bg="cus-1",
                value_size="heading-2", value_color="red", subtitle_color="red",
            ),
        ],
    }


def _v4_target_rows(view: UnifiedOpportunityViewV1) -> list[dict]:
    if not view.targets:
        return []
    rows: list[dict] = []
    for idx in range(0, len(view.targets), 2):
        pair = view.targets[idx : idx + 2]
        cols = []
        for target in pair:
            if target.exit_fraction is not None:
                label = f"{_safe_text(target.label)} · 减仓{_format_pct_trim(target.exit_fraction)}"
            else:
                label = _safe_text(target.label)
            price_text = format_tick_decimal(target.price) if target.price is not None else "未建立"
            if target.net_r is not None:
                r_sub = f"+{target.net_r}R（净R）" if not target.net_r.startswith(("-", "+")) else f"{target.net_r}R（净R）"
            elif target.gross_r is not None:
                r_sub = f"+{target.gross_r}R（毛）" if not target.gross_r.startswith(("-", "+")) else f"{target.gross_r}R（毛）"
            elif target.reason:
                r_sub = _safe_text(target.reason)
            else:
                r_sub = "R 未计算"
            color = "green" if target.price is not None else "grey-600"
            cols.append(
                _v4_kpi_column(
                    label, price_text, r_sub, bg="cus-2" if target.price is not None else "cus-0",
                    value_size="heading-2", value_color=color, subtitle_color=color,
                )
            )
        rows.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "6px",
                "columns": cols,
            }
        )
    return rows


def _v4_exit_allocation_elements(view: UnifiedOpportunityViewV1) -> list[dict]:
    alloc = view.exit_allocation
    if not alloc.available:
        return [
            _v4_md(
                f"<font color='grey-600'>价格单位 {view.quote_asset} · 分批减仓比例：未提供（UNAVAILABLE） · 移动止损规则：未提供（UNAVAILABLE）</font>",
                text_size="notation",
            )
        ]
    palette = ("cus-4", "cus-5", "cus-6")
    cols = []
    for idx, (label, frac, weight) in enumerate(alloc.segments):
        bg = palette[min(idx, len(palette) - 1)]
        pct_text = _format_pct_trim(frac)
        text = f"**{pct_text}**" if label == "尾仓" else f"**{_safe_text(label)} {pct_text}**"
        cols.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": weight,
                "vertical_align": "top",
                "padding": "4px 2px",
                "vertical_spacing": "0",
                "elements": [_v4_md(text, text_size="notation", text_align="center")],
                "background_style": bg,
            }
        )
    caption_parts = [f"价格单位 {view.quote_asset}"]
    if alloc.runner_fraction is not None:
        runner_pct = _format_pct_trim(alloc.runner_fraction)
        note = f" / {escape_feishu_markup(alloc.runner_note)}" if alloc.runner_note else ""
        caption_parts.append(f"尾仓{runner_pct}{note}")
    else:
        caption_parts.append("分批止盈合计 100%")
    return [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "3px",
            "columns": cols,
        },
        _v4_md(f"<font color='grey-600'>{' · '.join(caption_parts)}</font>", text_size="notation"),
    ]


def _v4_risk_section(view: UnifiedOpportunityViewV1) -> list[dict]:
    risk = view.risk
    profile_code = f" ({_safe_text(risk.risk_profile)})" if risk.risk_profile else ""
    qty_val = format_tick_decimal(risk.quantity, grouping=False) if risk.quantity is not None else "未计算"
    qty_sub = (
        f"名义 {format_tick_decimal(risk.notional_usdt)} USDT"
        if risk.notional_usdt is not None else ""
    )
    risk_val = format_tick_decimal(risk.actual_risk_usdt) if risk.actual_risk_usdt is not None else "未计算"
    risk_sub = (
        f"预算 {format_tick_decimal(risk.effective_risk_budget_usdt)} USDT"
        if risk.effective_risk_budget_usdt is not None else ""
    )
    if risk.sizing_status == "OK":
        constraint = f" · 约束 {_safe_text(risk.binding_constraint)}" if risk.binding_constraint else ""
        lev = f" · 交易后杠杆 {risk.post_trade_leverage}x" if risk.post_trade_leverage else ""
        caption = f"风险范围 {risk.configured_risk_range}{constraint}{lev} · 模型估计止损损失（非保证最大亏损），仅辅助预算，非自动下单。"
    else:
        reason = f"（{_safe_text(risk.sizing_reason_code)}）" if risk.sizing_reason_code else ""
        caption = f"缺少账户或有效仓位证据{reason}，未分配实际风险预算。"

    return [
        _v4_md(f"**仓位与风险**  <font color='grey-600'>{risk.risk_profile_label}{profile_code}</font>", text_size="heading-4"),
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "6px",
            "columns": [
                _v4_kpi_column(f"建议数量 · {_safe_text(risk.base_asset)}", qty_val, qty_sub, bg="cus-0", value_size="heading-3"),
                _v4_kpi_column("模型估计止损 · USDT", risk_val, risk_sub, bg="cus-0", value_size="heading-3"),
            ],
        },
        _v4_md(f"<font color='grey-600'>{caption}</font>", text_size="notation"),
    ]


def _v4_ai_blue_section(view: UnifiedOpportunityViewV1) -> dict:
    adv = view.advisory
    tier_tag = f" ({_safe_text(adv.routing_tier)})" if adv.routing_tier else ""
    if adv.state == "VERIFIED":
        summary_prefix = f"**{DELIVERY_LABEL_VERIFIED}{tier_tag}**"
    elif adv.state == "FALLBACK":
        summary_prefix = f"**{_safe_text(adv.delivery_label)}**"
    elif adv.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        summary_prefix = f"**{DELIVERY_LABEL_AI_DISABLED}**"
    else:
        summary_prefix = "**确定性核心模式**"

    panel_elements: list[dict] = []
    if adv.state == "VERIFIED":
        panel_elements.append(
            _v4_md(f"**支持依据**\n{_escape_v4_text(adv.grounded_thesis or UNAVAILABLE, max_len=800)}")
        )
        if adv.contradictory_evidence:
            lines = "\n".join(f"• {_escape_v4_text(item, max_len=300)}" for item in adv.contradictory_evidence)
            panel_elements.append(_v4_md(f"**反方剧本 / 矛盾证据**\n{lines}"))
        if adv.uncertainty_notes:
            lines = "\n".join(f"• {_escape_v4_text(item, max_len=300)}" for item in adv.uncertainty_notes)
            panel_elements.append(_v4_md(f"**不确定性提示**\n{lines}"))
        if adv.failure_scenarios:
            lines = "\n".join(f"• {_escape_v4_text(item, max_len=300)}" for item in adv.failure_scenarios)
            panel_elements.append(_v4_md(f"**失效情景**\n{lines}"))
        if adv.conditional_playbook:
            panel_elements.append(
                _v4_md(f"**入场前核实**\n{_escape_v4_text(adv.conditional_playbook, max_len=600)}")
            )
        if adv.referenced_numbers:
            panel_elements.append(_v4_md("**绑定权威数值（Core/风控）**", text_size="notation"))
            for field_name, val in adv.referenced_numbers:
                panel_elements.append(_v4_kv_row(_safe_text(field_name), format_tick_decimal(val, grouping=False)))
    else:
        note_line = (
            f"\n拒绝/降级原因：{_safe_text(adv.rejection_note)}"
            if adv.rejection_note else ""
        )
        panel_elements.append(
            _v4_md(
                f"**确定性回退说明**\n{_escape_v4_text(adv.summary_line, max_len=400)}{note_line}\n"
                "AI 未改变任何入场/止损/目标几何、资格状态、风险预算或生命周期判定。"
            )
        )

    if view.exit_allocation.available and view.exit_allocation.scenarios:
        panel_elements.append(_v4_md("**分批退出情景 · 毛R**"))
        for scenario in view.exit_allocation.scenarios:
            color = "green" if scenario.gross_r > 0 else ("red" if scenario.gross_r < 0 else "grey-950")
            panel_elements.append(
                _v4_kv_row(scenario.label, _format_r(scenario.gross_r), value_color=color, bold_value=True)
            )
        panel_elements.append(
            _v4_md("假设按指定目标及原止损/失效位成交，不含手续费、滑点及资金费率，非收益预测。", text_size="notation")
        )

    model_meta = (
        f"AI 标签：{_safe_text(adv.delivery_label)} · 档位：{_safe_text(adv.routing_tier)} · "
        f"请求模型：{_safe_text(adv.model_requested)} · 执行模型：{_safe_text(adv.model_executed)}"
    )
    panel_elements.append(_v4_md(f"<font color='grey-600'>{model_meta}</font>", text_size="notation"))

    panel_title = (
        "完整 AI 复核（展开）"
        if adv.state == "VERIFIED"
        else ("AI 降级说明（展开）" if adv.state == "FALLBACK" else "AI 状态说明（展开）")
    )

    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "10px",
                "vertical_spacing": "6px",
                "elements": [
                    _v4_md("<font color='blue'>**AI 机会研判**</font>", text_size="heading-4"),
                    _v4_md(f"{summary_prefix} · {_escape_v4_text(adv.summary_line, max_len=240)}"),
                    _v4_collapsible(panel_title, panel_elements),
                ],
                "background_style": "cus-3",
            }
        ],
    }


def _v4_details_panel(view: UnifiedOpportunityViewV1) -> dict:
    ms = view.market_state
    risk = view.risk
    entry_band_text = (
        f"{format_tick_decimal(view.entry_low)} – {format_tick_decimal(view.entry_high)}"
        if view.is_entry_band
        else (format_tick_decimal(view.entry_reference) if view.entry_reference is not None else "未建立")
    )
    invalidation_text = format_tick_decimal(view.invalidation_price) if view.invalidation_price is not None else "未提供"
    hard_stop_text = format_tick_decimal(view.hard_stop) if view.hard_stop is not None else "未提供"
    atr_unit_frag = f" ({ms.atr_unit})" if ms.atr_unit else ""
    atr_text = f"{format_tick_decimal(ms.atr_4h)}{atr_unit_frag}" if ms.atr_4h is not None else "未提供"
    atr_1h_text = f"{format_tick_decimal(ms.atr_1h)}{atr_unit_frag}" if ms.atr_1h is not None else "未提供"
    stop_atr_text = ms.stop_to_atr_ratio or "未计算"
    stop_sem_text = {
        "SAME_LEVEL_INVALIDATION_AS_HARD_STOP": "结构失效位同位作为硬止损（未另设独立硬止损）",
        "DISTINCT_HARD_STOP_AND_INVALIDATION": "硬止损与结构失效位分别独立定义",
        "HARD_STOP_ONLY": "仅定义硬止损（未单独提供结构失效位）",
        "INVALIDATION_ONLY": "仅定义结构失效位（无独立硬止损）",
    }.get(view.stop_semantics, "未提供")
    funding_text = (
        f"{ms.funding_rate}（{ms.funding_provenance}）" if ms.funding_rate is not None else "未提供"
    )
    key_level_text = ms.key_level_distance or "未提供"
    net_r_text = f"{view.net_planned_r}R" if view.net_planned_r is not None else "未计算"
    actual_risk_text = (
        f"{format_tick_decimal(risk.actual_risk_usdt)} USDT"
        if risk.actual_risk_usdt is not None else "未计算"
    )
    cost_text = (
        f"费 {risk.fee_bps}bps / 滑点 {risk.slippage_bps}bps"
        if risk.fee_bps is not None and risk.slippage_bps is not None
        else (f"单边费率 {risk.fee_bps}bps" if risk.fee_bps is not None else "未提供")
    )

    elements = [
        _v4_kv_row("结构失效位", invalidation_text),
        _v4_kv_row("硬止损", hard_stop_text),
        _v4_kv_row("止损/失效语义", stop_sem_text),
        _v4_kv_row("允许入场区间", entry_band_text),
        _v4_kv_row("4H ATR", atr_text),
        _v4_kv_row("1H ATR", atr_1h_text),
        _v4_kv_row("失效/止损距离 ÷ ATR", stop_atr_text),
        _v4_kv_row("资金费率", funding_text),
        _v4_kv_row("关键位距离", key_level_text),
        _v4_kv_row("净计划 R", net_r_text),
        _v4_kv_row("费用/滑点假设", cost_text),
        _v4_kv_row("实际风险分配", actual_risk_text),
        _v4_kv_row("配置风险范围", risk.configured_risk_range),
        _v4_kv_row("组合风险范围", risk.configured_portfolio_range),
        _v4_kv_row("杠杆上限", risk.leverage_cap),
        _v4_kv_row("账户上下文", _safe_text(risk.account_context_status)),
        _v4_md(
            f"来源：{_escape_v4_text(ms.quote_provenance, max_len=240)}。"
            "结构失效位与硬止损均不保证实际成交价格，损失可能超过估计。",
            text_size="notation",
        ),
    ]
    return _v4_collapsible("行情与风控详情", elements)


def _v4_audit_panel(view: UnifiedOpportunityViewV1) -> dict:
    strategy_ver = f"@{_safe_text(view.strategy_version)}" if view.strategy_version else ""
    lines = [
        f"评估时间：{utc8_compact(view.evaluated_ms)}",
        f"行情截至：{utc8_compact(view.source_as_of_ms)}",
        f"候选到期：{utc8_compact(view.expires_at_ms)}",
        f"策略：{_safe_text(view.strategy_id)}{strategy_ver} · 通道：{_safe_text(view.horizon_lane)}",
        f"市场状态：{_safe_text(view.market_status)} · 方向：{_safe_text(view.direction)}",
        f"资格：{_safe_text(view.advisory_eligibility)} / {_safe_text(view.economic_status)}",
        f"风险档位：{_safe_text(view.risk.risk_profile)} · 策略版本：{_safe_text(view.policy_version)}",
        f"Card ID：{_safe_text(view.card_id, bound_id=True)}",
        f"Episode ID：{_safe_text(view.episode_id, bound_id=True)}",
        f"Candidate ID：{_safe_text(view.candidate_id, bound_id=True)}",
        f"Publication SHA-256：{_safe_text(view.source_publication_sha256, bound_id=True)}",
    ]
    if view.revision is not None:
        lines.append(f"修订版本：rev {view.revision}")
    lines.extend(
        [
            f"AI 研判：{_safe_text(view.advisory.delivery_label)} · advisory_id={_safe_text(view.advisory.advisory_id, bound_id=True)}",
            f"证据通道：{_safe_text(view.evidence_lane)}（{_safe_text(view.raw_evidence)}）",
            "TRADE=DISABLED",
        ]
    )
    if view.is_historical_demo:
        lines.append("历史样本演示（已过期，非实时信号，禁止写入运行状态）。")
    return _v4_collapsible("策略与审计记录", [_v4_md("\n".join(lines), text_size="notation")])


def render_unified_opportunity_card(view: UnifiedOpportunityViewV1) -> dict:
    """Pure JSON 2.0 V4 unified premium card renderer from a verified UnifiedOpportunityViewV1."""
    if type(view) is not UnifiedOpportunityViewV1:
        raise BridgeError("UNIFIED_VIEW_REQUIRED")

    body_elements: list[dict] = [
        _v4_banner(view),
        _v4_market_state_row(view),
    ]
    if view.entry_reference is not None or view.hard_stop is not None or view.invalidation_price is not None:
        body_elements.append(_v4_entry_stop_row(view))
    body_elements.extend(_v4_target_rows(view))
    if view.targets or view.exit_allocation.available:
        body_elements.extend(_v4_exit_allocation_elements(view))
    body_elements.append({"tag": "hr"})
    body_elements.extend(_v4_risk_section(view))
    body_elements.append(_v4_ai_blue_section(view))
    body_elements.append(_v4_details_panel(view))
    body_elements.append(_v4_audit_panel(view))

    footer_mode = (
        "历史样式演示"
        if view.is_historical_demo
        else ("SYNTHETIC 演练" if view.evidence_lane == "SYNTHETIC" else "V4 Unified · TRADE=DISABLED")
    )
    footer_ts = utc8_short(view.evaluated_ms)
    body_elements.append(
        _v4_md(f"<font color='grey-600'>QUANT · {footer_ts} · {footer_mode}</font>", text_size="notation", text_align="center")
    )

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "style": {"color": {k: dict(v) for k, v in V4_STYLE_COLORS.items()}},
        },
        "header": _v4_header(view),
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "8px",
            "elements": body_elements,
        },
    }


def with_unified_review_buttons(
    rendered_v4: dict,
    card: dict,
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
    view: UnifiedOpportunityViewV1 | None = None,
    revision: int | None = None,
    include_unified_envelope: bool = False,
    is_historical_demo: bool = False,
    now_ms: int | None = None,
    allow_synthetic: bool = False,
    include_intended_action: bool = False,
    include_trade_actions: bool = False,
    trade_mode: str = "DISABLED",
) -> dict:
    """Attach HMAC-bound review actions (or opt-in V4 Opportunity trade actions) to a V4 card."""
    if type(include_trade_actions) is not bool:
        raise BridgeError("REVIEW_CALLBACK_INVALID")
    if include_trade_actions:
        from .trade_cards import with_opportunity_trade_buttons

        return with_opportunity_trade_buttons(
            rendered_v4,
            card,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            signing_key=signing_key,
            view=view,
            revision=revision,
            trade_mode=trade_mode,
            is_historical_demo=is_historical_demo,
            now_ms=now_ms,
            allow_synthetic=allow_synthetic,
        )
    if type(rendered_v4) is not dict or rendered_v4.get("schema") != "2.0" or type(rendered_v4.get("body")) is not dict:
        raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
    if is_historical_demo or (view is not None and view.is_historical_demo) or card.get("historical_demo") is True:
        raise BridgeError("REVIEW_CALLBACK_HISTORICAL_FORBIDDEN")
    if not allow_synthetic and card_evidence(card) != "GENUINE":
        raise BridgeError("REVIEW_CALLBACK_SYNTHETIC_FORBIDDEN")
    if view is not None and (view.is_terminal or view.is_expired):
        raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

    episode = card.get("episode")
    if (
        type(episode) is not dict
        or card.get("market_status") not in ("WATCH", "EXECUTABLE")
        or not positive_timestamp(episode.get("expires_at_ms"))
        or not positive_timestamp(card.get("evaluated_ms"))
        or card["evaluated_ms"] >= episode["expires_at_ms"]
        or (now_ms is not None and now_ms >= episode["expires_at_ms"])
    ):
        raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

    effective_revision = revision if revision is not None else (view.revision if view is not None else None)
    if effective_revision is not None and (type(effective_revision) is not int or effective_revision < 1):
        raise BridgeError("INVALID_CARD_REVISION")

    binding = {
        "episode_id": stable_id(episode.get("episode_id"), hashed=True),
        "card_id": stable_id(card.get("card_id"), hashed=True),
    }
    if effective_revision is not None:
        binding["revision"] = effective_revision
    if include_unified_envelope or effective_revision is not None:
        binding["card_format"] = RENDER_MODE_UNIFIED_PREMIUM_V4
    buttons = dict(UNIFIED_REVIEW_BUTTONS)
    if include_intended_action:
        buttons["intended_action"] = REVIEW_BUTTONS["intended_action"]

    columns = []
    for action, label in buttons.items():
        if action not in REVIEW_BUTTONS:
            raise BridgeError("REVIEW_CALLBACK_INVALID")
        payload = binding | {"action": action}
        action_id = review_action_id(
            payload, chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key,
        )
        columns.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": label},
                        "type": "default",
                        "width": "fill",
                        "value": payload | {"action_id": action_id},
                    }
                ],
            }
        )

    action_row = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": columns,
    }
    existing = list(rendered_v4["body"]["elements"])
    insert_at = max(0, len(existing) - 1)
    updated_elements = [*existing[:insert_at], action_row, *existing[insert_at:]]
    return {
        **rendered_v4,
        "body": {**rendered_v4["body"], "elements": updated_elements},
    }


def render_opportunity_candidate(
    card: dict,
    *,
    render_mode: str = DEFAULT_CANDIDATE_RENDER_MODE,
    market_context=None,
    event=None,
    advisory: EventAdvisoryV2 | None = None,
    delivery_label: str | None = None,
    advisory_note: str | None = None,
    advisory_metadata: AdvisoryMetadataV1 | None = None,
    authoritative_policy=None,
    sizing=None,
    assessment=None,
    risk_policy=None,
    instrument_leverage=None,
    atr_4h=None,
    router_state=None,
    exit_fractions=None,
    runner_note: str | None = None,
    revision: int | None = None,
    symbols=SYMBOLS,
    now_ms: int | None = None,
    expected_policy_version: str | None = None,
    max_advisory_age_ms: int = DEFAULT_MAX_ADVISORY_AGE_MS,
    stale_advisory_policy: str = "REJECT",
    is_historical_demo: bool = False,
) -> dict:
    """Render an opportunity candidate in UNIFIED_PREMIUM_V4 (default) or DUAL_CARD fallback."""
    if render_mode not in RENDER_MODES:
        raise BridgeError("INVALID_RENDER_MODE")
    if render_mode == RENDER_MODE_DUAL_CARD:
        if event is not None:
            dual = render_event_cards_v2(
                card,
                market_context,
                event,
                advisory=advisory,
                delivery_label=delivery_label,
                advisory_metadata=advisory_metadata,
                now_ms=now_ms,
                expected_policy_version=expected_policy_version,
            )
            return {
                "render_mode": RENDER_MODE_DUAL_CARD,
                "card_unified": None,
                "view": None,
                **dual,
            }
        card_a = render_card(
            card,
            market_context=market_context,
            symbols=symbols,
            advisory_metadata=advisory_metadata,
            now_ms=now_ms,
            expected_policy_version=expected_policy_version,
        )
        if delivery_label == DELIVERY_LABEL_FALLBACK:
            card_a = label_deterministic_fallback(card_a)
        return {
            "render_mode": RENDER_MODE_DUAL_CARD,
            "card_unified": None,
            "view": None,
            "card_a": card_a,
            "card_b": None,
            "delivery_label": delivery_label,
        }

    view = build_unified_opportunity_view(
        card,
        market_context=market_context,
        event=event,
        advisory=advisory,
        delivery_label=delivery_label,
        advisory_note=advisory_note,
        advisory_metadata=advisory_metadata,
        authoritative_policy=authoritative_policy,
        sizing=sizing,
        assessment=assessment,
        risk_policy=risk_policy,
        instrument_leverage=instrument_leverage,
        atr_4h=atr_4h,
        router_state=router_state,
        exit_fractions=exit_fractions,
        runner_note=runner_note,
        revision=revision,
        symbols=symbols,
        now_ms=now_ms,
        expected_policy_version=expected_policy_version,
        max_advisory_age_ms=max_advisory_age_ms,
        stale_advisory_policy=stale_advisory_policy,
        is_historical_demo=is_historical_demo,
    )
    return {
        "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
        "card_unified": render_unified_opportunity_card(view),
        "view": view,
        "card_a": None,
        "card_b": None,
        "delivery_label": view.advisory.delivery_label,
    }


_SUMMARY_DISP_STYLE = {
    "EXECUTABLE": ("green", "可执行"),
    "WATCH": ("orange", "观察中"),
    "NO_SETUP": ("grey-600", "无形态"),
    "INVALID": ("red", "已失效"),
    "SOURCE_BLOCKED": ("red", "源阻断"),
    "NOT_EVALUATED": ("blue", "未评估"),
    "MISSING_DATA": ("red", "缺失"),
    "INVALID_DATA": ("red", "数据无效"),
    "UNSUPPORTED_DATA": ("grey-600", "不支持"),
}


def _short_summary_symbol(symbol: str) -> str:
    return symbol[:-4] if symbol.endswith("USDT") and len(symbol) > 4 else symbol


def _compact_structure_cell(structure_label: str, bucket: str) -> str:
    compact_map = {
        "1D/4H 多头": "<font color='green'>1D/4H多</font>",
        "1D/4H 空头": "<font color='red'>1D/4H空</font>",
        "4H 多头": "<font color='green'>4H多</font>",
        "4H 空头": "<font color='red'>4H空</font>",
        "4H 震荡": "<font color='grey-600'>4H震荡</font>",
        "4H 过渡": "<font color='orange'>4H过渡</font>",
        "未提供": "<font color='grey-600'>-</font>",
    }
    if structure_label in compact_map:
        return compact_map[structure_label]
    abbreviated = (
        structure_label.replace("上行", "多")
        .replace("下行", "空")
        .replace("震荡", "震")
        .replace("过渡", "渡")
    )
    color = {"UP": "green", "DOWN": "red", "TRANSITION": "orange"}.get(bucket, "grey-600")
    return f"<font color='{color}'>{_escape_v4_text(abbreviated, max_len=24)}</font>"


def _compact_change_cell(change_pct: str | None, available: bool) -> str:
    if not available or change_pct is None:
        return "<font color='grey-600'>-</font>"
    escaped = _escape_v4_text(change_pct, max_len=16)
    if change_pct.startswith("+"):
        return f"<font color='green'>{escaped}</font>"
    if change_pct.startswith(("−", "-")):
        return f"<font color='red'>{escaped}</font>"
    return f"<font color='grey-600'>{escaped}</font>"


def _v4_compact_kpi(
    label: str,
    value: str,
    *,
    bg: str,
    value_color: str = "grey-950",
) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "padding": "6px",
        "vertical_spacing": "2px",
        "elements": [
            _v4_md(f"<font color='grey-600'>{label}</font>", text_size="notation", text_align="center"),
            _v4_md(f"<font color='{value_color}'>**{value}**</font>", text_size="heading-2", text_align="center"),
        ],
        "background_style": bg,
    }


def render_market_summary_card(view: MarketSummaryViewV1) -> dict:
    """Render one mobile-first JSON 2.0 V4 Premium 4H ALL-SYMBOL market summary card."""
    if type(view) is not MarketSummaryViewV1:
        raise BridgeError("MARKET_SUMMARY_VIEW_REQUIRED")

    if view.coverage_status == "ZERO_VALID_FACTS":
        template = "red"
    elif view.coverage_status == "PARTIAL" or view.invalid_count > 0 or view.source_blocked_count > 0:
        template = "orange"
    elif view.executable_count > 0:
        template = "turquoise"
    elif view.watch_count > 0:
        template = "blue"
    else:
        template = "grey"

    prefix = "演练 · " if view.evidence_lane == "SYNTHETIC" else ""
    total_syms = len(view.configured_symbols)
    cov_compact = f"{view.valid_fact_count}/{total_syms}"
    if view.coverage_status == "ZERO_VALID_FACTS":
        subtitle = f"{utc8_short(view.tick_ms)} · 4H · 零有效事实 {cov_compact}"
    elif view.coverage_status == "PARTIAL":
        subtitle = f"{utc8_short(view.tick_ms)} · 4H · 部分覆盖 {cov_compact}"
    else:
        subtitle = f"{utc8_short(view.tick_ms)} · 4H · {cov_compact}"

    header = {
        "template": template,
        "title": {"tag": "plain_text", "content": f"{prefix}QUANT · 市场全景"},
        "subtitle": {"tag": "plain_text", "content": subtitle},
    }

    dist = view.structure_distribution
    dist_parts = [
        f"<font color='green'>多 {dist.up_symbols}</font>",
        f"<font color='red'>空 {dist.down_symbols}</font>",
        f"<font color='grey-600'>震荡 {dist.range_symbols}</font>",
        f"<font color='orange'>过渡 {dist.transition_symbols}</font>",
    ]
    if dist.unavailable_symbols > 0:
        dist_parts.append(f"<font color='grey-600'>未知 {dist.unavailable_symbols}</font>")

    scope_tags: list[str] = []
    if view.evidence_lane == "SYNTHETIC":
        scope_tags.append('<text_tag color="red">演练</text_tag>')
    if view.coverage_status == "ZERO_VALID_FACTS":
        scope_tags.append('<text_tag color="red">零有效事实</text_tag>')
    elif view.coverage_status == "PARTIAL":
        scope_tags.append(f'<text_tag color="orange">覆盖 {cov_compact}</text_tag>')
    if view.horizon_counts.coverage_status == "B2_ONLY":
        scope_tags.append('<text_tag color="orange">仅基础 B2</text_tag>')
    elif view.horizon_counts.coverage_status == "MULTI_HORIZON_PARTIAL":
        scope_tags.append('<text_tag color="orange">多周期部分</text_tag>')
    else:
        scope_tags.append('<text_tag color="green">多周期完整</text_tag>')

    direction_strip = _v4_md(
        f"**方向分布**  {' · '.join(dist_parts)}  {' '.join(scope_tags)}",
        text_size="notation",
    )

    # Compact 3-column KPI strip (drop repetitive units; surface abnormal only when > 0)
    kpi_row = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_compact_kpi(
                "可执行",
                str(view.executable_count),
                bg="cus-2" if view.executable_count else "cus-0",
                value_color="green" if view.executable_count else "grey-950",
            ),
            _v4_compact_kpi(
                "观察中",
                str(view.watch_count),
                bg="cus-3" if view.watch_count else "cus-0",
                value_color="blue" if view.watch_count else "grey-950",
            ),
            _v4_compact_kpi(
                "无形态",
                str(view.no_setup_count),
                bg="cus-0",
                value_color="grey-950",
            ),
        ],
    }

    abnormal = view.invalid_count + view.source_blocked_count + view.not_evaluated_count + view.missing_or_invalid_count
    abnormal_banner = None
    if abnormal > 0:
        abn_items = []
        if view.invalid_count:
            abn_items.append(f"已失效 {view.invalid_count}")
        if view.source_blocked_count:
            abn_items.append(f"源阻断 {view.source_blocked_count}")
        if view.not_evaluated_count:
            abn_items.append(f"未评估 {view.not_evaluated_count}")
        if view.missing_or_invalid_count:
            abn_items.append(f"缺失/无效 {view.missing_or_invalid_count}")
        abnormal_banner = {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "6px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "top",
                    "padding": "6px 8px",
                    "vertical_spacing": "2px",
                    "elements": [
                        _v4_md(
                            f"<font color='red'>**异常/缺失 {abnormal}**</font>  "
                            f"<font color='grey-600'>{' · '.join(abn_items)}</font>",
                            text_size="notation",
                        )
                    ],
                    "background_style": "cus-1",
                }
            ],
        }

    # Priority Watch / Executable section placed BEFORE the full symbol table
    priority_rows = [
        *[r for r in view.rows if r.disposition == "EXECUTABLE"],
        *[r for r in view.rows if r.disposition == "WATCH"],
    ]
    priority_section = None
    if priority_rows:
        priority_elements: list[dict] = [_v4_md("<font color='blue'>**重点关注**</font>", text_size="heading-4")]
        for prow in priority_rows:
            dir_zh = f" · {DIRECTION[prow.direction]}" if prow.direction in DIRECTION else ""
            tag_color = "green" if prow.disposition == "EXECUTABLE" else "orange"
            disp_zh = _SUMMARY_DISP_STYLE[prow.disposition][1]
            price_disp = format_display_price(prow.latest_price)
            reason_zh = (
                prow.dominant_blocker_zh
                or translate_summary_reason(prow.dominant_blocker)
                or ("满足行情侧执行条件" if prow.disposition == "EXECUTABLE" else "等待触发确认")
            )
            prox_frag = (
                f" · 距确认线 {format_display_price(prow.watch_proximity_usdt)}"
                if prow.watch_proximity_usdt is not None else ""
            )
            priority_elements.append(
                _v4_md(
                    f"**{_safe_text(prow.symbol)}**{dir_zh}  <text_tag color=\"{tag_color}\">{disp_zh}</text_tag>  "
                    f"**{price_disp}**\n"
                    f"<font color='grey-600'>{_escape_v4_text(reason_zh, max_len=64)}{prox_frag}</font>",
                    text_size="notation",
                )
            )
        priority_section = {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "6px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "top",
                    "padding": "8px",
                    "vertical_spacing": "4px",
                    "elements": priority_elements,
                    "background_style": "cus-2" if view.executable_count else "cus-3",
                }
            ],
        }

    # Compact 1-row-per-symbol table: Symbol | Formatted Price | 1D/4H Structure | 4H Change | Concise Status
    col_weights = (2, 3, 3, 2, 2)

    def _table_row(cells: tuple[tuple[str, str], ...], *, bg: str | None = None) -> dict:
        cols = []
        for weight, (text, align) in zip(col_weights, cells, strict=True):
            col: dict = {
                "tag": "column",
                "width": "weighted",
                "weight": weight,
                "vertical_align": "center",
                "padding": "4px 2px",
                "vertical_spacing": "0",
                "elements": [_v4_md(text, text_size="notation", text_align=align)],
            }
            if bg is not None:
                col["background_style"] = bg
            cols.append(col)
        return {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "4px",
            "columns": cols,
        }

    table_elements: list[dict] = [
        _table_row(
            (
                ("<font color='grey-600'>标的</font>", "left"),
                ("<font color='grey-600'>价格(USDT)</font>", "right"),
                ("<font color='grey-600'>1D/4H结构</font>", "center"),
                ("<font color='grey-600'>4H涨跌</font>", "right"),
                ("<font color='grey-600'>状态</font>", "right"),
            )
        )
    ]
    any_missing_4h_change = False
    for row in view.rows:
        disp_color, disp_zh = _SUMMARY_DISP_STYLE[row.disposition]
        sym_cell = f"**{_safe_text(_short_summary_symbol(row.symbol))}**"
        price_cell = f"**{format_display_price(row.latest_price)}**" if row.latest_price is not None else "<font color='grey-600'>-</font>"
        struct_cell = _compact_structure_cell(row.structure_label, row.structure_bucket)
        if not row.change_4h_available or row.change_4h_pct is None:
            any_missing_4h_change = True
        chg_cell = _compact_change_cell(row.change_4h_pct, row.change_4h_available)
        if row.disposition in ("EXECUTABLE", "WATCH"):
            status_cell = f"<font color='{disp_color}'>**{disp_zh}**</font>"
        else:
            status_cell = f"<font color='{disp_color}'>{disp_zh}</font>"
        row_bg = "cus-2" if row.disposition == "EXECUTABLE" else ("cus-3" if row.disposition == "WATCH" else "cus-0")
        table_elements.append(
            _table_row(
                (
                    (sym_cell, "left"),
                    (price_cell, "right"),
                    (struct_cell, "center"),
                    (chg_cell, "right"),
                    (status_cell, "right"),
                ),
                bg=row_bg,
            )
        )
    if any_missing_4h_change:
        table_elements.append(
            _v4_md(
                "<font color='grey-600'>注：4H涨跌 “-” 表示本轮发布暂无可验证的已收盘4H涨跌幅。</font>",
                text_size="notation",
            )
        )

    # Compact multi-horizon radar counts (4–12h / 24–48h / 72–120h)
    hc = view.horizon_counts

    def _hc_val(count: int | None) -> str:
        return str(count) if count is not None else "-"

    hc_scope = {
        "B2_ONLY": "仅基础 B2",
        "MULTI_HORIZON_PARTIAL": f"覆盖 {len(hc.evaluated_symbols)}/{total_syms}",
        "MULTI_HORIZON_COMPLETE": f"完整 {len(hc.evaluated_symbols)}/{total_syms}",
    }[hc.coverage_status]

    horizon_block = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_compact_kpi("4–12h", _hc_val(hc.intraday_candidates), bg="cus-0", value_color="green" if hc.intraday_candidates else "grey-950"),
            _v4_compact_kpi("24–48h", _hc_val(hc.swing_short_candidates), bg="cus-0", value_color="blue" if hc.swing_short_candidates else "grey-950"),
            _v4_compact_kpi("72–120h", _hc_val(hc.swing_medium_candidates), bg="cus-0", value_color="blue" if hc.swing_medium_candidates else "grey-950"),
        ],
    }

    summary_box = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "8px",
                "vertical_spacing": "4px",
                "elements": [
                    _v4_md("<font color='blue'>**市场结论**</font>", text_size="heading-4"),
                    _v4_md(_escape_v4_text(view.deterministic_summary, max_len=400), text_size="notation"),
                ],
                "background_style": "cus-3",
            }
        ],
    }

    # Technical metadata, exact prices, Funding/OI/ATR, and raw reason codes preserved in collapsed details
    quality_elements: list[dict] = []
    for row in view.rows:
        exact_price = format_tick_decimal(row.latest_price, grouping=False) if row.latest_price is not None else "UNAVAILABLE"
        fund_txt = f"{row.funding_rate}({row.funding_provenance})" if row.funding_rate is not None else "未提供"
        oi_txt = row.oi_delta_base if row.oi_delta_base is not None else row.oi_status
        atr4_txt = format_tick_decimal(row.atr_4h) if row.atr_4h is not None else "未提供"
        atr1_txt = format_tick_decimal(row.atr_1h) if row.atr_1h is not None else "未提供"
        miss_txt = ",".join(row.missing_features) if row.missing_features else "无"
        raw_codes = (
            ", ".join(_safe_text(code) for code in row.raw_reasons)
            if row.raw_reasons
            else (_safe_text(row.dominant_blocker) if row.dominant_blocker else "NONE")
        )
        zh_note = f"（{_escape_v4_text(row.dominant_blocker_zh, max_len=48)}）" if row.dominant_blocker_zh else ""
        quality_elements.append(
            _v4_md(
                f"**{_safe_text(row.symbol)}** · 原价 {exact_price}({row.price_source}) · 原始原因 {raw_codes}{zh_note}\n"
                f"<font color='grey-600'>上下文 {row.context_status} · 费率 {fund_txt} · "
                f"OI {oi_txt} · 4H ATR {atr4_txt} · 1H ATR {atr1_txt} · 缺失 {miss_txt}</font>",
                text_size="notation",
            )
        )
    quality_panel = _v4_collapsible("指标与原因详情（费率 / OI / ATR / 原始代码）", quality_elements)

    audit_lines = [
        f"4H 窗口时间：{utc8_compact(view.tick_ms)}",
        f"行情发布截至：{utc8_compact(view.as_of_ms)}",
        f"汇总 ID：{_safe_text(view.summary_id, bound_id=True)}",
        f"Publication SHA-256：{_safe_text(view.source_publication_sha256, bound_id=True)}",
        f"Config SHA-256：{_safe_text(view.config_sha256, bound_id=True)}",
        f"配置标的（{total_syms}）：{', '.join(view.configured_symbols)}",
        f"多周期覆盖：{hc.coverage_status} · {hc.coverage_note}",
        f"证据通道：{view.evidence_lane} · 可交付状态：{'READY' if view.deliverable_publication_ready else 'NOT_DELIVERABLE'}",
        "AI汇总 OFF（AI_SUMMARY=OFF · 零额外采集 · 仅同发布因果事实） · TRADE=DISABLED",
    ]
    audit_panel = _v4_collapsible("覆盖范围与审计记录", [_v4_md("\n".join(audit_lines), text_size="notation")])

    footer = _v4_md(
        f"<font color='grey-600'>QUANT · 市场全景 · {utc8_short(view.tick_ms)}</font>",
        text_size="notation",
        text_align="center",
    )

    body_elements: list[dict] = [direction_strip, kpi_row]
    if abnormal_banner is not None:
        body_elements.append(abnormal_banner)
    if priority_section is not None:
        body_elements.append(priority_section)
    body_elements.extend([
        {"tag": "hr"},
        *table_elements,
        {"tag": "hr"},
        _v4_md(f"**多周期雷达**  <font color='grey-600'>{hc_scope}</font>", text_size="notation"),
        horizon_block,
        summary_box,
        quality_panel,
        audit_panel,
        footer,
    ])

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "style": {"color": {k: dict(v) for k, v in V4_STYLE_COLORS.items()}},
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "8px",
            "elements": body_elements,
        },
    }
