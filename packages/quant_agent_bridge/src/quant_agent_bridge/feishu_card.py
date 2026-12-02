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
from .review_privacy import stable_id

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


def _advisory_metadata_lines(meta: AdvisoryMetadataV1, raw_plan, episode):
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
    plan = raw_plan if isinstance(raw_plan, dict) else {}
    side = plan.get("direction") or (episode.get("direction") if isinstance(episode, dict) else None)
    entry_zone = meta.conditional_entry_zone
    if entry_zone is None and plan.get("entry_low") is not None and plan.get("entry_high") is not None:
        entry_zone = f"{display(plan.get('entry_low'))} – {display(plan.get('entry_high'))}"
    elif entry_zone is None and plan.get("entry_fill") is not None:
        entry_zone = display(plan.get("entry_fill"))
    stop_val = meta.conditional_stop if meta.conditional_stop is not None else plan.get("hard_stop")
    tp1_val = meta.conditional_tp1
    if tp1_val is None:
        for row in plan.get("targets") or ():
            if isinstance(row, dict) and row.get("label") == "TP1" and row.get("price") is not None:
                tp1_val = row["price"]
                break
    if entry_zone is not None or stop_val is not None or tp1_val is not None:
        side_label = DIRECTION.get(side, _safe_text(side)) if side else UNAVAILABLE
        yield (
            f"条件交易几何：方向 {side_label} · 入场 {display(entry_zone)} · "
            f"硬止损 {display(stop_val)} · TP1 {display(tp1_val)}"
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
    if (meta.conditional_entry_zone is not None or meta.conditional_stop is not None
            or meta.conditional_tp1 is not None):
        yield (
            f"Conditional geometry: entry={display(meta.conditional_entry_zone)} · "
            f"stop={display(meta.conditional_stop)} · tp1={display(meta.conditional_tp1)}"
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
        elements.extend(block("策略资格与跨周期上下文", *_advisory_metadata_lines(advisory_metadata, raw_plan, episode)))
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
