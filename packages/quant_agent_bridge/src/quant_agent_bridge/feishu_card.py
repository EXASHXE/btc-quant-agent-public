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
    SUMMARY_REASON_LABELS,
    MarketSummaryViewV1,
    format_display_price,
    translate_summary_reason,
)
from .review_privacy import stable_id
from .unified_opportunity_view import (
    DEFAULT_CANDIDATE_RENDER_MODE,
    DEFAULT_MAX_ADVISORY_AGE_MS,
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
    EXCHANGE_OI_PROVENANCE,
    HORIZON_LABELS,
    OBSERVED_QUOTE_SOURCE,
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    RENDER_MODES,
    UnifiedOpportunityViewV1,
    _format_pct_trim,
    _format_r,
    build_unified_opportunity_view,
    format_analytical_decimal,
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


_GUARDIAN_COPY = {
    "STOP_LOSS_PROXIMITY": ("接近止损位", "标记价接近守卫跟踪的止损位。", "核对行情与保护单状态。"),
    "LIQUIDATION_PROXIMITY": ("接近强平价", "标记价已进入强平预警范围。", "立即核对交易所持仓、保证金及保护单。"),
    "STRUCTURAL_INVALIDATION": ("结构失效", "已触发缓存结构或手动计划的失效条件。", "复核持仓依据和现有保护单。"),
    "MISSING_PROTECTIVE_STOP": ("未观测到保护性止损", "已查阅常规与条件委托，未观测到覆盖该持仓的保护性止损。",
                                "立即在交易所核对持仓及保护性订单。"),
    "PROTECTION_MISMATCH": ("保护单与计划或仓位不符", "保护单价格或数量与计划或仓位存在差异。",
                            "核对实际委托价格和覆盖数量。"),
    "PROTECTION_UNKNOWN": ("保护状态待核", "委托数据不完整，无法确认保护性订单。", "直接在交易所核对保护性订单。"),
}
_GUARDIAN_PROTECTION = {
    "EXCHANGE_PROTECTED": "已观测到交易所保护",
    "PARTIAL_PROTECTION": "仅部分覆盖",
    "UNPROTECTED": "未观测到有效保护",
    "PROTECTION_UNKNOWN": "待核实",
    "UNKNOWN": "无法确认",
}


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
    from .native_card_ui import callout, caption, colored, header, native_card, panel
    from .v6_visual_ui import highlight_strip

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
        caption(f"{_escape_v4_text(scope)} · {now:%m/%d %H:%M} UTC+8"),
        callout(f"**{severity}** · {cause}", tone, icon="guard"),
        highlight_strip(f"账户快照 {account} · 保护状态 {_GUARDIAN_PROTECTION[alert.protection_status]}", role=tone, icon="guard"),
        caption(next_action),
        caption(colored("规则告警 · 只读 · 无 AI", "secondary")),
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
    body.append(panel("告警审计", "guardian_audit", caption("  \n".join(details)), icon="audit"))
    return native_card(header(f"持仓守卫 · {headline}", template=template, icon="guard"), body)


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


def _v4_collapsible(title: str, elements: list[dict], *, element_id: str | None = None) -> dict:
    panel = {
        "tag": "collapsible_panel",
        "expanded": False,
        "padding": "8px 8px 8px 8px",
        "vertical_spacing": "6px",
        "border": {"color": "grey", "corner_radius": "6px"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "padding": "4px 0px 4px 8px",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "size": "16px 16px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": elements,
    }
    if element_id is not None:
        panel["element_id"] = element_id
    return panel


_V51_FEATURE_LABELS = {
    "REGIME": "周期状态",
    "POOLS": "流动性位",
    "VP7": "成交分布",
    "ACTIVITY": "买卖不平衡",
    "COMPRESSION": "流方差",
    "FLOW": "扫荡代理",
    "OI": "OI",
    "FUNDING": "资金费率",
}


def _v51_kv_grid(items: list[tuple[str, str]]) -> list[dict]:
    """Render concise label/value pairs as mobile-safe 2-column JSON 2.0 grids."""
    rows: list[dict] = []
    for start in range(0, len(items), 2):
        chunk = items[start:start + 2]
        if len(chunk) == 2:
            cells = tuple(f"<font color='grey-600'>{label}</font>\n{value}" for label, value in chunk)
            rows.append(_v5_columns(cells, weights=(1, 1)))
        else:
            label, value = chunk[0]
            rows.append(_v4_md(f"<font color='grey-600'>{label}</font> · {value}", text_size="notation"))
    return rows


def _v51_format_oi_delta_text(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = raw.strip().split(None, 1)
    formatted = format_analytical_decimal(parts[0], signed=True)
    if formatted == "暂不可用":
        return _escape_v4_text(raw, max_len=24)
    if len(parts) == 2 and parts[1].strip():
        return f"{formatted} {_safe_text(parts[1].strip())}"
    return formatted


def _v51_missing_inputs(view: UnifiedOpportunityViewV1) -> tuple[str, tuple[str, ...]]:
    """Group material missing inputs into one truthful, compact data-quality indicator."""
    ms = view.market_state
    missing: list[str] = []
    if ms.atr_4h is None and ms.atr_1h is None:
        missing.append("ATR")
    elif ms.atr_4h is None:
        missing.append("4H ATR")
    elif ms.atr_1h is None:
        missing.append("1H ATR")
    if ms.funding_rate is None:
        missing.append("资金费率")
    if ms.oi_base is None and ms.oi_delta_base is None:
        missing.append("OI")
    if view.market_status in ("WATCH", "EXECUTABLE") and ms.spread_usdt is None:
        missing.append("价差")
    for feat in ms.missing_features:
        label = _V51_FEATURE_LABELS.get(feat, _safe_text(feat))
        if label not in missing:
            missing.append(label)

    if ms.context_status in ("CONTEXT_ABSENT", "UNAVAILABLE", "SOURCE_UNAVAILABLE"):
        if not missing:
            return "仅基础行情（缺 Radar 上下文）", ()
        return f"仅基础行情（未提供：{'、'.join(missing[:3])}{'等' if len(missing) > 3 else ''}）", tuple(missing)
    if not missing:
        return "完整", ()
    if len(missing) <= 3:
        return f"部分缺口（未提供：{'、'.join(missing)}）", tuple(missing)
    return f"部分缺口（缺 {len(missing)} 项：{'、'.join(missing[:3])}等）", tuple(missing)


def _v51_next_eval_condition(view: UnifiedOpportunityViewV1) -> str:
    reason = view.reasons[0] if view.reasons else None
    return {
        "REGIME_NOT_DIRECTIONAL": "等待 4H 方向确立（下一根4H收盘）",
        "ONE_HOUR_TREND_NOT_ALIGNED": "等待 1H 与 4H 趋势对齐",
        "4H_REGIME_PAUSED": "等待 4H 方向恢复",
        "NO_FAMILY_MATCH": "等待新信号K线收盘",
        "NO_SETUP_CLEAN": "等待新信号K线收盘",
    }.get(reason, "等待新信号K线收盘")


def _v51_no_setup_overview(view: UnifiedOpportunityViewV1) -> list[dict]:
    ms = view.market_state
    price_label = "最新标记价 (USDT)" if ms.price_source == "MARK_PRICE" else "最新参考价 (USDT)"
    price_val = f"**{format_display_price(ms.mark_price)}**" if ms.mark_price is not None else "暂不可用"
    if ms.structure_label != "未提供":
        struct_val = f"<font color='{ms.structure_color}'>**{_escape_v4_text(ms.structure_label)}**</font>"
    else:
        struct_val = "暂不可用"

    if ms.atr_4h is not None and ms.atr_1h is not None:
        vol_val = f"4H **{format_analytical_decimal(ms.atr_4h)}** · 1H **{format_analytical_decimal(ms.atr_1h)}**"
        vol_label = "ATR 波动参考 (USDT)"
    elif ms.atr_4h is not None:
        vol_val = f"4H ATR **{format_analytical_decimal(ms.atr_4h)}**"
        vol_label = "ATR 波动参考 (USDT)"
    elif ms.atr_1h is not None:
        vol_val = f"1H ATR **{format_analytical_decimal(ms.atr_1h)}**"
        vol_label = "ATR 波动参考 (USDT)"
    elif ms.volatility_label != "未提供":
        vol_val = _escape_v4_text(ms.volatility_label)
        vol_label = "波动状态"
    else:
        vol_val = "波动数据暂缺"
        vol_label = "波动状态"

    quality, _ = _v51_missing_inputs(view)
    if quality == "完整" and ms.funding_rate is not None:
        cov_val = f"完整 · 费率 {ms.funding_rate}"
    elif ms.funding_rate is not None and quality.startswith("部分缺口"):
        cov_val = f"{quality} · 费率 {ms.funding_rate}"
    else:
        cov_val = quality

    return [
        _v5_columns((f"{price_label}\n{price_val}", f"趋势结构\n{struct_val}"), weights=(5, 6)),
        _v5_columns((f"{vol_label}\n{vol_val}", f"数据完整度\n{cov_val}"), weights=(5, 6)),
    ]


def _v51_blocked_overview(view: UnifiedOpportunityViewV1) -> dict:
    conclusion = "**未完成策略评估**" if view.market_status == "SOURCE_BLOCKED" else "**尚未执行策略评估**"
    quality, _ = _v51_missing_inputs(view)
    return _v5_columns((f"评估结论\n{conclusion}", f"数据完整度\n{quality}"), weights=(5, 6))


def _v5_columns(cells: tuple[str, ...], *, weights: tuple[int, ...]) -> dict:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": weight,
                "vertical_align": "top",
                "padding": "0",
                "elements": [_v4_md(cell, text_size="notation")],
            }
            for cell, weight in zip(cells, weights, strict=True)
        ],
    }


def _v5_card(header: dict, elements: list[dict]) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "8px 12px",
            "vertical_spacing": "4px",
            "elements": elements,
        },
    }


def _v5_opportunity_header(view: UnifiedOpportunityViewV1) -> dict:
    status = view.market_status
    template, state = {
        "WATCH": ("orange" if view.direction == "SHORT" else "turquoise", "观察中"),
        "EXECUTABLE": ("carmine" if view.direction == "SHORT" else "green", "行情侧可执行"),
        "INVALID": ("red", "策略失效"),
        "NO_SETUP": ("grey", "无入场形态"),
        "NOT_EVALUATED": ("blue", "未评估"),
        "SOURCE_BLOCKED": ("blue", "数据受阻"),
    }[status]
    if view.is_historical_demo:
        state = "历史已过期"
    elif view.is_expired and status != "INVALID":
        template, state = "red", "已到期"
    side = DIRECTION.get(view.direction) if status in ("WATCH", "EXECUTABLE", "INVALID") else None
    prefix = "演练 · " if view.evidence_lane == "SYNTHETIC" else ""
    title = " · ".join(part for part in (_safe_text(view.symbol), side, state) if part)
    strategy = "策略暂不可用" if view.strategy_id == UNAVAILABLE else _safe_text(view.strategy_id)
    if view.horizon_lane in HORIZON_LABELS:
        subtitle_tail = HORIZON_LABELS[view.horizon_lane]
    elif status == "NO_SETUP":
        stamp = utc8_short(view.evaluated_ms) if view.evaluated_ms else None
        subtitle_tail = f"常规巡检 · {stamp}" if stamp and stamp != UNAVAILABLE else "常规巡检"
    elif status == "SOURCE_BLOCKED":
        stamp = utc8_short(view.evaluated_ms) if view.evaluated_ms else None
        subtitle_tail = f"数据受阻 · {stamp}" if stamp and stamp != UNAVAILABLE else "数据受阻"
    elif status == "NOT_EVALUATED":
        stamp = utc8_short(view.evaluated_ms) if view.evaluated_ms else None
        subtitle_tail = f"待策略评估 · {stamp}" if stamp and stamp != UNAVAILABLE else "待策略评估"
    elif status == "INVALID" or view.is_expired:
        stamp = utc8_short(view.evaluated_ms) if view.evaluated_ms else None
        subtitle_tail = f"终态复核 · {stamp}" if stamp and stamp != UNAVAILABLE else "终态复核"
    else:
        subtitle_tail = "周期暂不可用"
    return {
        "template": template,
        "title": {"tag": "plain_text", "content": prefix + title},
        "subtitle": {"tag": "plain_text", "content": f"{strategy} · {subtitle_tail}"},
    }


def _v5_entry_stop(view: UnifiedOpportunityViewV1) -> dict:
    if view.is_entry_band:
        entry = f"{format_tick_decimal(view.entry_low)}–{format_tick_decimal(view.entry_high)}"
        entry_label = "计划入场区间" if view.market_status == "EXECUTABLE" else "参考入场区间"
    else:
        entry = format_tick_decimal(view.entry_reference) if view.entry_reference is not None else "未建立"
        entry_label = "计划入场价" if view.market_status == "EXECUTABLE" else "参考入场价"
    stop = format_tick_decimal(view.hard_stop) if view.hard_stop is not None else "未建立"
    distance = f" · {view.stop_distance_pct}" if view.hard_stop is not None and view.stop_distance_pct else ""
    return _v5_columns(
        (f"{entry_label} ({view.quote_asset})\n**{entry}**", f"计划止损价\n**{stop}**{distance}"),
        weights=(6, 5),
    )


def _v5_target_lines(view: UnifiedOpportunityViewV1, *, compact: bool = False) -> list[str]:
    lines = []
    unavailable: dict[str | None, list[str]] = {}
    for target in view.targets[:3]:
        label = _escape_v4_text(target.label, max_len=12)
        if target.price is None:
            unavailable.setdefault(target.reason, []).append(label)
            continue
        net_r = f" · 净 {format_human_decimal(target.net_r)}R" if target.net_r is not None and not compact else ""
        lines.append(f"{label} **{format_display_price(target.price)}**{net_r}")

    if compact and lines:
        if view.net_planned_r is not None:
            lines.append(f"净 {format_human_decimal(view.net_planned_r)}R")
        lines = [" · ".join(lines)]
    if compact and len(unavailable) > 1:
        labels = [label for group in unavailable.values() for label in group]
        lines.append(f"{'/'.join(labels)} 未建立（见分析详情）")
    else:
        for reason, labels in unavailable.items():
            explanation = translate_summary_reason(reason)
            suffix = f"（{explanation}）" if explanation else ""
            lines.append(f"{'/'.join(labels)} 未建立{suffix}")
    return lines or ["止盈目标未建立"]


def _v5_risk_lines(view: UnifiedOpportunityViewV1) -> list[str]:
    risk = view.risk
    facts = []
    if risk.quantity is not None:
        facts.append(f"{format_tick_decimal(risk.quantity, grouping=False)} {risk.base_asset}")
    if risk.actual_risk_usdt is not None:
        facts.append(f"预计止损损失 {format_tick_decimal(risk.actual_risk_usdt)} USDT")
    if not facts:
        budget = risk.effective_risk_budget_usdt
        if budget is not None:
            return [f"仓位暂不可用 · 风险预算 {format_tick_decimal(budget)} USDT"]
        return ["仓位暂不可用"]
    if risk.quantity is None or risk.actual_risk_usdt is None:
        facts.append("部分仓位数据暂不可用")
    return ["固定R仓位 · " + " · ".join(facts)]


def _v5_blocker_lines(view: UnifiedOpportunityViewV1) -> list[str]:
    reason = view.reasons[0] if view.reasons else None
    lines = [f"主阻塞 · {translate_summary_reason(reason) or '暂不可用'}"]
    if reason in ("FIRST_OBSTACLE_ROOM_INSUFFICIENT", "TP1_AFTER_COST_R_INSUFFICIENT"):
        actual = f"{format_human_decimal(view.blocker_actual_r)}R" if view.blocker_actual_r is not None else "未建立"
        required = f"{format_human_decimal(view.blocker_required_r)}R" if view.blocker_required_r is not None else "暂不可用"
        lines.append(f"净 {actual} / 门槛 {required}")
    first_obstacle = view.market_state.first_obstacle_price
    if first_obstacle is not None:
        lines[-1] += f" · 首障碍 {format_display_price(first_obstacle)}"

    trigger = {
        "FIRST_OBSTACLE_ROOM_INSUFFICIENT": "复核首障碍净空间",
        "FIRST_OBSTACLE_UNESTABLISHED": "等待首道障碍建立",
        "TP1_AFTER_COST_R_INSUFFICIENT": "复核 TP1 扣费净盈亏比",
        "OUTSIDE_ENTRY_ZONE": "价格回到参考入场区间",
        "REFERENCE_DEPTH_INSUFFICIENT": "复核参考深度",
        "QUOTE_DEPTH_INCONSISTENT": "复核报价与深度",
        "MARK_INDEX_BASIS_LIMIT": "复核标记价与指数基差",
        "FIVE_MINUTE_ADVERSE_MOMENTUM": "复核5m反向动量",
        "4H_REGIME_PAUSED": "等待4H方向恢复",
    }.get(reason)
    if trigger is None:
        if view.confirmation_line is not None:
            trigger = f"确认线 {format_tick_decimal(view.confirmation_line)}"
            if reason in TRIGGER_REASONS or reason == "WAITING_TRIGGER":
                trigger = f"15m 收盘确认 · {trigger}"
        else:
            trigger = TRIGGER_REASONS.get(reason, "暂不可用")
    lines.append(f"下一触发 · {trigger}")
    return lines


def _v5_ai_line(view: UnifiedOpportunityViewV1) -> str:
    advisory = view.advisory
    if advisory.state == "VERIFIED":
        return f"AI · {_escape_v4_text(advisory.summary_line, max_len=24)}"
    if advisory.delivery_label == DELIVERY_LABEL_AI_DISABLED:
        return "AI 研判未启用"
    if advisory.delivery_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY:
        if advisory.rejection_note:
            return "AI · 按策略跳过（确定性核心模式）"
        if view.market_status in ("NO_SETUP", "NOT_EVALUATED", "SOURCE_BLOCKED") or view.is_terminal:
            return "AI · 无触发事件（确定性核心模式）"
        return "AI · 确定性核心模式"
    return "AI 研判暂不可用"


def _v5_authority_line(view: UnifiedOpportunityViewV1) -> str:
    if view.is_historical_demo:
        return "非实时信号 · 禁止写入"
    parts = ["仅观察 / 未执行"]
    economic_label = {
        "UNVALIDATED": "经济性未验证",
        "FROZEN_CONTROL": "冻结对照",
        "ECONOMICALLY_QUALIFIED": "经济性已验证",
    }.get(view.economic_status)
    if economic_label:
        parts.append(economic_label)
    if view.conflict_tags:
        parts.append("跨周期冲突")
    return " · ".join(parts)


def _v5_opportunity_details(view: UnifiedOpportunityViewV1) -> dict:
    ms = view.market_state
    risk = view.risk
    elements: list[dict] = [_v4_md("**市场与波动**", text_size="notation")]

    market_pairs: list[tuple[str, str]] = []
    if ms.structure_label != "未提供":
        market_pairs.append(("趋势结构", _escape_v4_text(ms.structure_label)))
    if ms.volatility_label != "未提供":
        market_pairs.append(("波动状态", _escape_v4_text(ms.volatility_label)))
    if ms.orderbook_label != "未复核":
        market_pairs.append(("盘口状态", _escape_v4_text(ms.orderbook_label)))
    if ms.atr_4h is not None:
        market_pairs.append(("4H ATR", f"{format_analytical_decimal(ms.atr_4h)} USDT"))
    if ms.atr_1h is not None:
        market_pairs.append(("1H ATR", f"{format_analytical_decimal(ms.atr_1h)} USDT"))
    if ms.funding_rate is not None:
        market_pairs.append(("资金费率", ms.funding_rate))
    if ms.oi_base is not None:
        oi_label = "交易所时点持仓量" if ms.oi_provenance == EXCHANGE_OI_PROVENANCE else "持仓量 OI"
        market_pairs.append((oi_label, f"OI {format_analytical_decimal(ms.oi_base)} {view.base_asset}"))
    if ms.oi_delta_base is not None:
        market_pairs.append(("OI 变化 (5m)", f"{format_analytical_decimal(ms.oi_delta_base, signed=True)} {view.base_asset}"))
    if ms.spread_usdt is not None:
        observed = view.market_status == "NO_SETUP" and ms.liquidity_source == OBSERVED_QUOTE_SOURCE
        spread_label = "报价样本价差" if observed else "盘口价差"
        market_pairs.append((spread_label, f"价差 {format_analytical_decimal(ms.spread_usdt)} USDT"))
    if view.evaluated_ms is not None:
        market_pairs.append(("评估时间", utc8_compact(view.evaluated_ms)))
    if market_pairs:
        elements.extend(_v51_kv_grid(market_pairs))

    quality_label, _ = _v51_missing_inputs(view)
    elements.append(_v4_md(f"数据完整度 · {quality_label}", text_size="notation"))

    note_lines: list[str] = []
    if ms.key_level_distance and not view.is_terminal and view.market_status in ("WATCH", "EXECUTABLE"):
        note_lines.append(f"首道结构障碍 · {_escape_v4_text(ms.key_level_distance)}")
    if ms.obstacle_levels and not view.is_terminal and view.market_status in ("WATCH", "EXECUTABLE"):
        levels = " / ".join(f"{frame} {format_tick_decimal(price)}" for frame, price in ms.obstacle_levels)
        note_lines.append(f"支撑/阻力 · {levels}")
    if view.reasons:
        note_lines.append("策略依据 · " + " / ".join(translate_summary_reason(reason) for reason in view.reasons))
    if note_lines:
        elements.append(_v4_md("\n".join(note_lines), text_size="notation"))

    if not view.is_terminal and view.market_status in ("WATCH", "EXECUTABLE"):
        elements.append(_v4_md("**交易几何与风控**", text_size="notation"))
        geom_pairs: list[tuple[str, str]] = []
        if view.entry_reference is not None:
            geom_pairs.append(("入场参考价", f"{format_tick_decimal(view.entry_reference)} {view.quote_asset}"))
        if view.invalidation_price is not None:
            geom_pairs.append(("失效位", f"结构失效位 {format_tick_decimal(view.invalidation_price)}"))
        if ms.stop_to_atr_ratio is not None:
            geom_pairs.append(("止损距离 / ATR", ms.stop_to_atr_ratio))
        if view.net_planned_r is not None:
            geom_pairs.append(("净计划盈亏比", f"{format_analytical_decimal(view.net_planned_r, grouping=False)}R"))
        if risk.configured_risk_range != "未提供":
            geom_pairs.append(("单笔风险配置", risk.configured_risk_range))
        if risk.configured_portfolio_range != "未提供":
            geom_pairs.append(("组合风险上限", risk.configured_portfolio_range))
        geom_pairs.append(("杠杆上限", risk.leverage_cap))
        if risk.effective_risk_budget_usdt is not None:
            geom_pairs.append(("风险预算", f"{format_analytical_decimal(risk.effective_risk_budget_usdt)} USDT"))
        if risk.notional_usdt is not None:
            geom_pairs.append(("名义金额", f"{format_analytical_decimal(risk.notional_usdt)} USDT"))
        if risk.fee_bps is not None or risk.slippage_bps is not None:
            fee_txt = f"{format_analytical_decimal(risk.fee_bps, grouping=False)}bps" if risk.fee_bps is not None else "未提供"
            slip_txt = f"{format_analytical_decimal(risk.slippage_bps, grouping=False)}bps" if risk.slippage_bps is not None else "未提供"
            geom_pairs.append(("费率 / 滑点", f"单边 {fee_txt} · 滑点 {slip_txt}"))
        if geom_pairs:
            elements.extend(_v51_kv_grid(geom_pairs))

        for target in view.targets:
            price = format_tick_decimal(target.price, grouping=False) if target.price is not None else "未建立"
            net = format_analytical_decimal(target.net_r, grouping=False, unavailable="未提供")
            gross = format_analytical_decimal(target.gross_r, grouping=False, unavailable="未提供")
            fraction = f" · 减仓 {_format_pct_trim(target.exit_fraction)}" if target.exit_fraction is not None else ""
            reason = translate_summary_reason(target.reason)
            suffix = f" · {reason}" if reason else ""
            elements.append(_v5_columns(
                (f"**{_escape_v4_text(target.label)}** · {price}{fraction}", f"净 {net}R / 毛 {gross}R{suffix}"),
                weights=(5, 6),
            ))
        if view.exit_allocation.runner_note:
            elements.append(_v4_md(f"尾仓规则 · {_escape_v4_text(view.exit_allocation.runner_note)}", text_size="notation"))
        if view.exit_allocation.scenarios:
            scen_lines = [f"退出情景 · {scenario.label} {_format_r(scenario.gross_r)}（毛R）" for scenario in view.exit_allocation.scenarios]
            elements.append(_v4_md("\n".join(scen_lines), text_size="notation"))

    advisory = view.advisory
    if advisory.state == "VERIFIED" and not view.is_terminal:
        ai_lines = [f"**AI 研判详情**", f"AI 依据 · {_escape_v4_text(advisory.summary_line)}"]
        for label, items in (
            ("矛盾证据", advisory.contradictory_evidence),
            ("不确定性", advisory.uncertainty_notes),
            ("失效情景", advisory.failure_scenarios),
        ):
            ai_lines.extend(f"{label} · {_escape_v4_text(item, max_len=300)}" for item in items)
        if advisory.conditional_playbook:
            ai_lines.append(f"条件核实 · {_escape_v4_text(advisory.conditional_playbook)}")
        elements.append(_v4_md("\n".join(ai_lines), text_size="notation"))
        if advisory.referenced_numbers:
            ref_pairs = [(_escape_v4_text(field), _escape_v4_text(value)) for field, value in advisory.referenced_numbers]
            elements.extend(_v51_kv_grid(ref_pairs))
    return _v4_collapsible("L1 · 分析详情", elements, element_id="l1_details")


def _v5_audit_reason(code: str) -> str:
    # Known enum values are public, even when their length resembles an opaque ID.
    return _safe_text(code, bound_id=code in SUMMARY_REASON_LABELS)


def _v5_opportunity_audit(view: UnifiedOpportunityViewV1) -> dict:
    advisory, ms, risk = view.advisory, view.market_state, view.risk
    is_candidate = view.market_status in ("WATCH", "EXECUTABLE")
    lines = [
        f"评估 {utc8_compact(view.evaluated_ms)} · 行情截至 {utc8_compact(view.source_as_of_ms)}",
    ]
    if view.expires_at_ms is not None:
        lines.append(f"候选到期 {utc8_compact(view.expires_at_ms)} · {_escape_v4_text(ms.quote_provenance)}")
    else:
        lines.append(f"行情来源 · {_escape_v4_text(ms.quote_provenance)}")

    strat_ver = f"@{_safe_text(view.strategy_version)}" if view.strategy_version is not None else ""
    lines.append(f"Schema {_safe_text(view.source_schema)} / {view.schema} · 策略 {_safe_text(view.strategy_id)}{strat_ver}")

    meta_parts = []
    if view.policy_version is not None:
        meta_parts.append(f"策略配置 {_safe_text(view.policy_version)}")
    if view.horizon_lane is not None:
        meta_parts.append(f"周期 {_safe_text(view.horizon_lane)}")
    if view.revision is not None:
        meta_parts.append(f"修订 {_safe_text(view.revision)}")
    if meta_parts:
        lines.append(" · ".join(meta_parts))

    if is_candidate or view.stop_semantics != UNAVAILABLE or view.entry_kind != UNAVAILABLE:
        lines.append(f"止损语义 {_safe_text(view.stop_semantics)} · 入场类型 {_safe_text(view.entry_kind)}")

    status_parts = [f"市场状态 {view.market_status}"]
    if view.direction is not None:
        status_parts.append(f"方向 {_safe_text(view.direction)}")
    status_parts.append(f"{_safe_text(view.evidence_lane)} / {_safe_text(view.raw_evidence)}")
    lines.append(" · ".join(status_parts))

    if view.advisory_eligibility is not None or view.economic_status is not None or risk.risk_profile is not None:
        lines.append(
            f"资格 {_safe_text(view.advisory_eligibility)} / {_safe_text(view.economic_status)} · "
            f"风险档位 {_safe_text(risk.risk_profile)}"
        )
    if is_candidate or risk.sizing_status != UNAVAILABLE or risk.account_context_status != UNAVAILABLE:
        sizing_frag = f"仓位 {risk.sizing_status}"
        if risk.sizing_reason_code is not None:
            sizing_frag += f" / {_safe_text(risk.sizing_reason_code)}"
        constraint_frag = f" · 约束 {_safe_text(risk.binding_constraint)}" if risk.binding_constraint is not None else ""
        lines.append(f"{sizing_frag}{constraint_frag} · 账户 {_safe_text(risk.account_context_status)}")

    id_parts = [f"Card ID {_safe_text(view.card_id, bound_id=True)}"]
    if view.episode_id is not None:
        id_parts.append(f"Episode ID {_safe_text(view.episode_id, bound_id=True)}")
    lines.append(" · ".join(id_parts))
    if view.candidate_id is not None and view.candidate_id != view.card_id:
        lines.append(f"Candidate ID {_safe_text(view.candidate_id, bound_id=True)}")
    if view.source_publication_sha256 is not None:
        lines.append(f"Publication SHA-256 {_safe_text(view.source_publication_sha256, bound_id=True)}")

    if ms.atr_source != UNAVAILABLE or ms.atr_4h is not None or ms.atr_1h is not None:
        atr_parts = [f"ATR来源 {_safe_text(ms.atr_source)}"]
        if ms.atr_4h is not None:
            atr_parts.append(f"4H原值 {ms.atr_4h}")
        if ms.atr_1h is not None:
            atr_parts.append(f"1H原值 {ms.atr_1h}")
        if ms.atr_source_sha is not None:
            atr_parts.append(_safe_text(ms.atr_source_sha, bound_id=True))
        if ms.atr_available_ms is not None:
            atr_parts.append(f"可用 {utc8_compact(ms.atr_available_ms)}")
        lines.append(" · ".join(atr_parts))

    exact_target_rs = (
        [
            f"{_safe_text(target.label)} 净R原值 {target.net_r}"
            for target in view.targets
            if target.net_r is not None and "." in target.net_r and len(target.net_r.split(".", 1)[1]) > 2
        ]
        if is_candidate and not view.is_terminal
        else []
    )
    if exact_target_rs:
        lines.append("目标原值 · " + " / ".join(exact_target_rs))

    ai_parts = [f"AI {advisory.delivery_label}"]
    if advisory.routing_tier is not None:
        ai_parts.append(_safe_text(advisory.routing_tier))
    if advisory.generated_utc is not None:
        ai_parts.append(_safe_text(advisory.generated_utc))
    lines.append(" · ".join(ai_parts))
    if advisory.state == "VERIFIED" or advisory.model_requested is not None or advisory.model_executed is not None:
        lines.append(
            f"请求模型 {_safe_text(advisory.model_requested)} · 执行模型 {_safe_text(advisory.model_executed)}"
        )
    if advisory.advisory_id is not None or advisory.rejection_note is not None:
        adv_parts = []
        if advisory.advisory_id is not None:
            adv_parts.append(f"Advisory ID {_safe_text(advisory.advisory_id, bound_id=True)}")
        if advisory.rejection_note is not None:
            adv_parts.append(f"复核 {_safe_text(advisory.rejection_note)}")
        lines.append(" · ".join(adv_parts))

    _, missing_items = _v51_missing_inputs(view)
    if missing_items:
        lines.append("数据缺口 · " + " / ".join(missing_items))
    lines.append("原始原因 · " + (" / ".join(_v5_audit_reason(reason) for reason in view.reasons) or "NONE"))
    if view.conflict_tags:
        lines.append("冲突 · " + " / ".join(_safe_text(tag) for tag in view.conflict_tags))
    target_reasons = [f"{_safe_text(target.label)} {_v5_audit_reason(target.reason)}" for target in view.targets if target.reason]
    if target_reasons:
        lines.append("目标原因 · " + " / ".join(target_reasons))
    if view.is_historical_demo:
        lines.append("历史演示 · 非实时信号 · 禁止状态写入")
    lines.append("TRADE=DISABLED")
    return _v4_collapsible("L2 · 工程与审计", [_v4_md("\n".join(lines), text_size="notation")], element_id="l2_audit")


def render_unified_opportunity_card(view: UnifiedOpportunityViewV1) -> dict:
    """Render the state-adaptive V5.1 presentation from a verified unified view."""
    if type(view) is not UnifiedOpportunityViewV1:
        raise BridgeError("UNIFIED_VIEW_REQUIRED")

    elements = []
    lines = []
    status = view.market_status
    if status == "INVALID":
        reason = view.reasons[0] if view.reasons else None
        lines.append(f"失效原因 · {translate_summary_reason(reason) or '暂不可用'}")
        # Core supplies evaluation time and a mark snapshot on the invalidating scan.
        if reason in ("STRUCTURAL_INVALIDATION", "OPPOSING_4H_REGIME", "MISSED_NO_CHASE",
                      "EPISODE_EXPIRED", "TRIGGER_DEADLINE_PASSED"):
            lines.append(f"失效确认 · {utc8_short(view.evaluated_ms) if view.evaluated_ms else '暂不可用'}")
        else:
            lines.append("失效时间 · 暂不可用")
        if view.invalidation_observed_price is not None:
            lines.append(f"评估标记价 · {format_tick_decimal(view.invalidation_observed_price)} USDT")
        lines.extend(["失效前状态 · 暂不可用", "再评估 · 等待新信号K线收盘"])
    elif view.is_expired:
        lines.append(f"到期 · {utc8_short(view.expires_at_ms) if view.expires_at_ms else '暂不可用'}")
        lines.append("再评估 · 等待新信号K线收盘")
    elif status in ("WATCH", "EXECUTABLE"):
        elements.append(_v5_entry_stop(view))
        lines.extend(_v5_target_lines(view, compact=status == "WATCH"))
        if status == "EXECUTABLE":
            net_r = f"{format_human_decimal(view.net_planned_r)}R" if view.net_planned_r is not None else "暂不可用"
            lines.append(f"净盈亏比 · {net_r}")
        lines.extend(_v5_risk_lines(view))
        if status == "EXECUTABLE":
            segments = " / ".join(
                f"{_safe_text(label)} {_format_pct_trim(frac)}" for label, frac, _ in view.exit_allocation.segments
            )
            lines.append(f"退出分配 · {segments or '未建立'}")
        else:
            lines.extend(_v5_blocker_lines(view))
    elif status == "NO_SETUP":
        elements.extend(_v51_no_setup_overview(view))
        reason = view.reasons[0] if view.reasons else None
        lines.append(f"无入场原因 · {translate_summary_reason(reason) or '暂无有效形态'}")
        lines.append(f"下次评估 · {_v51_next_eval_condition(view)}")
    else:
        elements.append(_v51_blocked_overview(view))
        reason = view.reasons[0] if view.reasons else None
        if status == "SOURCE_BLOCKED":
            lines.append(f"阻断原因 · {translate_summary_reason(reason) or '数据源阻断'}")
            lines.append("状态说明 · 不可视为无入场形态")
            lines.append("恢复条件 · 数据源恢复后等待下一轮扫描")
        else:
            lines.append(f"评估状态 · {translate_summary_reason(reason) or '待策略评估'}")
            lines.append("状态说明 · 不可视为无入场形态")
            lines.append("下次评估 · 等待策略评估完成")
    lines.append(_v5_authority_line(view))
    if not view.is_terminal and status in ("WATCH", "EXECUTABLE", "NO_SETUP", "SOURCE_BLOCKED", "NOT_EVALUATED"):
        lines.append(_v5_ai_line(view))
    elements.extend([
        _v4_md("\n".join(lines), text_size="notation"),
        _v5_opportunity_details(view),
        _v5_opportunity_audit(view),
    ])
    return _v5_card(_v5_opportunity_header(view), elements)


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
    """Attach HMAC-bound review actions using the existing unified callback contract."""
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

    per_row = 2 if include_intended_action else 3
    action_rows = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "6px",
            "columns": columns[start:start + per_row],
        }
        for start in range(0, len(columns), per_row)
    ]
    existing = list(rendered_v4["body"]["elements"])
    insert_at = max(0, len(existing) - 1)
    updated_elements = [*existing[:insert_at], *action_rows, *existing[insert_at:]]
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
    client05: bool = False,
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
    if client05:
        from .client05_cards import render_opportunity

        rendered = render_opportunity(view, card)
    else:
        rendered = render_unified_opportunity_card(view)
    return {
        "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
        "card_unified": rendered,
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


def _compact_structure_cell(structure_label: str) -> str:
    if structure_label == "未提供":
        return "—/—"
    arrows = {"多头": "↑", "空头": "↓", "上行": "↑", "下行": "↓", "震荡": "↔", "过渡": "→"}
    for label, arrow in arrows.items():
        structure_label = structure_label.replace(label, arrow)
    compact = structure_label.replace(" ", "")
    if compact.startswith("1D/4H"):
        return f"{compact[-1]}/{compact[-1]}"
    if compact.startswith("4H"):
        return f"—/{compact[-1]}"
    return _escape_v4_text(compact.replace("1D", "").replace("4H", ""), max_len=7)

def _compact_change_cell(change_pct: str | None, available: bool) -> str:
    if not available or change_pct is None:
        return "—"
    escaped = _escape_v4_text(change_pct, max_len=16)
    color = "green" if change_pct.startswith("+") else "red" if change_pct.startswith(("−", "-")) else "grey-600"
    return f"<font color='{color}'>{escaped}</font>"


def render_market_summary_card(view: MarketSummaryViewV1) -> dict:
    """Render the V5 mobile-first, four-hour market overview."""
    if type(view) is not MarketSummaryViewV1:
        raise BridgeError("MARKET_SUMMARY_VIEW_REQUIRED")

    total = len(view.configured_symbols)
    coverage = f"{view.valid_fact_count}/{total}"
    if view.coverage_status == "ZERO_VALID_FACTS":
        template, bias = "red", "零有效事实"
    elif view.coverage_status == "PARTIAL":
        template, bias = "orange", f"{view.structure_distribution.bias_label} · 部分覆盖"
    else:
        template = "orange" if view.invalid_count or view.source_blocked_count else (
            "turquoise" if view.executable_count else "blue" if view.watch_count else "grey"
        )
        bias = view.structure_distribution.bias_label

    prefix = "演练 · " if view.evidence_lane == "SYNTHETIC" else ""
    header = {
        "template": template,
        "title": {"tag": "plain_text", "content": f"{prefix}QUANT · 市场全景"},
        "subtitle": {"tag": "plain_text", "content": f"{bias} · {utc8_short(view.tick_ms)} · {coverage}"},
    }

    hc = view.horizon_counts
    horizons = " / ".join(
        f"{window} {count if count is not None else '—'}"
        for window, count in (
            ("4-12h", hc.intraday_candidates),
            ("24-48h", hc.swing_short_candidates),
            ("72-120h", hc.swing_medium_candidates),
        )
    )
    note = {
        "B2_ONLY": "仅B2",
        "MULTI_HORIZON_PARTIAL": f"部分 {len(hc.evaluated_symbols)}/{total}",
        "MULTI_HORIZON_COMPLETE": "",
    }[hc.coverage_status]
    horizon_line = f"{horizons} · {note}" if note else horizons
    elements = [_v4_md(
        f"可执行 {view.executable_count} · 观察 {view.watch_count} · 无形态 {view.no_setup_count} · 失效 {view.invalid_count}\n"
        f"{horizon_line}",
        text_size="notation",
    )]

    symbols, prices, states = ["**币种 1D/4H**"], ["**现价 · 4H涨跌**"], ["**状态 / 主阻塞**"]
    for row in view.rows:
        color, status = _SUMMARY_DISP_STYLE[row.disposition]
        structure = _compact_structure_cell(row.structure_label)
        symbols.append(f"**{_safe_text(_short_summary_symbol(row.symbol))}** {structure}")
        price = format_display_price(row.latest_price) if row.latest_price is not None else "—"
        change = _compact_change_cell(row.change_4h_pct, row.change_4h_available)
        prices.append(f"{price} {change}")
        if row.disposition == "WATCH" and row.dominant_blocker_zh:
            short_reason = {
                "INDEPENDENT_15M_PENDING": "待确认",
                "FIRST_OBSTACLE_ROOM_INSUFFICIENT": "空间不足",
                "TP1_AFTER_COST_R_INSUFFICIENT": "净R不足",
                "OUTSIDE_ENTRY_ZONE": "偏离区间",
            }.get(row.dominant_blocker, row.dominant_blocker_zh)
            status = "观·" + _escape_v4_text(short_reason, max_len=5)
        states.append(f"<font color='{color}'>{status}</font>")
    elements.append(_v5_columns(
        ("\n".join(symbols), "\n".join(prices), "\n".join(states)), weights=(5, 8, 5),
    ))

    if view.watch_count:
        watch = next(row for row in view.rows if row.disposition == "WATCH")
        direction = f" {DIRECTION[watch.direction]}" if watch.direction in DIRECTION else ""
        blocker = _escape_v4_text(watch.dominant_blocker_zh or "阻塞暂不可用", max_len=13)
        proximity = (
            f" · 距确认线 {format_display_price(watch.watch_proximity_usdt)}"
            if watch.watch_proximity_usdt is not None else ""
        )
        elements.append(_v4_md(
            f"**重点观察 {_safe_text(_short_summary_symbol(watch.symbol))}{direction}** · {blocker}{proximity}",
            text_size="notation",
        ))

    analytical = [_v4_md(_escape_v4_text(view.deterministic_summary), text_size="notation")]
    if any(not row.change_4h_available or row.change_4h_pct is None for row in view.rows):
        analytical.append(_v4_md("4H涨跌显示 — 时，暂无可验证的已收盘4H涨跌幅。", text_size="notation"))
    audit_lines = [
        f"Schema {view.schema} · 4H 窗口 {utc8_compact(view.tick_ms)}",
        f"行情发布截至 {utc8_compact(view.as_of_ms)} · 评估 {utc8_compact(view.now_ms)}",
        f"汇总 ID {_safe_text(view.summary_id, bound_id=True)}",
        f"Publication SHA-256 {_safe_text(view.source_publication_sha256, bound_id=True)}",
        f"Config SHA-256 {_safe_text(view.config_sha256, bound_id=True)}",
        f"多周期覆盖 {hc.coverage_status} · {_escape_v4_text(hc.coverage_note)}",
        f"证据通道 {view.evidence_lane} · {'READY' if view.deliverable_publication_ready else 'NOT_DELIVERABLE'}",
        "AI汇总 OFF（AI_SUMMARY=OFF） · TRADE=DISABLED",
    ]
    for row in view.rows:
        symbol = _safe_text(row.symbol)
        left_parts = [f"**{symbol}** · {_escape_v4_text(row.dominant_blocker_zh or '暂无额外阻塞')}"]
        atr_parts = []
        if row.atr_4h is not None:
            atr_parts.append(f"4H ATR {format_analytical_decimal(row.atr_4h)}")
        if row.atr_1h is not None:
            atr_parts.append(f"1H {format_analytical_decimal(row.atr_1h)}")
        if atr_parts:
            left_parts.append(" · ".join(atr_parts) + " USDT")

        right_parts = []
        if row.funding_rate is not None:
            right_parts.append(f"费率 {row.funding_rate}")
        oi_clean = _v51_format_oi_delta_text(row.oi_delta_base)
        if oi_clean is not None:
            right_parts.append(f"OI变化 {oi_clean}")
        if row.oi_base is not None and row.oi_provenance == EXCHANGE_OI_PROVENANCE:
            right_parts.append(f"交易所时点 OI {format_analytical_decimal(row.oi_base)} {symbol.removesuffix('USDT')}")
        if row.spread_usdt is not None:
            spread_label = "报价样本价差" if row.liquidity_source == OBSERVED_QUOTE_SOURCE else "价差"
            right_parts.append(f"{spread_label} {format_analytical_decimal(row.spread_usdt)} USDT")
        if not right_parts:
            missing_lbls = [_V51_FEATURE_LABELS.get(f, _safe_text(f)) for f in row.missing_features if f != "ALL"]
            if missing_lbls:
                right_parts.append(f"数据缺口：{'、'.join(missing_lbls[:3])}")
            else:
                right_parts.append("附加指标暂缺")
        analytical.append(_v5_columns(
            ("\n".join(left_parts), "\n".join(right_parts)),
            weights=(6, 5),
        ))

        exact = format_tick_decimal(row.latest_price, grouping=False)
        raw = " / ".join(_v5_audit_reason(code) for code in row.raw_reasons) or _safe_text(row.dominant_blocker)
        missing = " / ".join(_safe_text(feature) for feature in row.missing_features) or "无"
        atr_audit = ""
        if row.atr_4h is not None or row.atr_1h is not None:
            atr_audit = f" · ATR原值 4H={row.atr_4h or UNAVAILABLE} / 1H={row.atr_1h or UNAVAILABLE}"
        audit_lines.append(
            f"{symbol} · 原价 {exact} ({_safe_text(row.price_source)}) · 原始原因 {raw}{atr_audit}\n"
            f"上下文 {_safe_text(row.context_status)} · 费率来源 {_safe_text(row.funding_provenance)} · OI {_safe_text(row.oi_status)} · 缺失 {missing}"
        )
    elements.extend([
        _v4_collapsible("L1 · 分析详情", analytical, element_id="l1_details"),
        _v4_collapsible("L2 · 工程与审计", [_v4_md("\n".join(audit_lines), text_size="notation")], element_id="l2_audit"),
    ])
    return _v5_card(header, elements)
