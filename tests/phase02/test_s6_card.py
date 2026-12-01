import json
from copy import deepcopy
from decimal import ROUND_DOWN, Context, localcontext

import pytest

from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import (
    escape_feishu_markup,
    format_human_decimal,
    render_card,
)


def make_market_context(card, *, namespace="RESEARCH_OFFLINE", basis="SYNTHETIC"):
    stamp = card["evaluation_receipt"]["source_published_venue_ms"]
    end = stamp - 60_000
    hour_end = (end // 3_600_000) * 3_600_000
    symbol = card["symbol"]
    base_asset = symbol.removesuffix("USDT")
    return {
        "schema_version": "QUANT_MARKET_CONTEXT_V1",
        "algorithm_version": "S6.1",
        "symbol": symbol,
        "namespace": namespace,
        "basis": basis,
        "as_of_ms": stamp,
        "end_ms": end,
        "available_at_ms": stamp,
        "source_sha": "c" * 64,
        "generation": 1,
        "context_status": "OK",
        "context_reason": "",
        "descriptive_only": True,
        "candle_completeness": {
            "5m": {"expected": 4032, "observed": 4032, "watermark_ms": end, "reason": ""},
            "15m": {"expected": 96, "observed": 96, "watermark_ms": end, "reason": ""},
            "1h": {"expected": 168, "observed": 168, "watermark_ms": hour_end, "reason": ""},
            "4h": {"expected": 90, "observed": 90, "watermark_ms": hour_end, "reason": ""},
            "1d": {"expected": 45, "observed": 45, "watermark_ms": hour_end, "reason": ""},
        },
        "features": {
            "regime": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {"regime_1d_4h": "1D_UP|4H_RANGE"},
            },
            "vp7": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 2016,
                    "bin_width": "0.50",
                    "poc": "100.000000",
                    "val": "98.00",
                    "vah": "102.00",
                    "vwap": "100.10",
                    "total_volume": "5000.00",
                    "bin_count": 20,
                    "vp_position": "AT_POC",
                },
            },
            "vp14": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 4032,
                    "bin_width": "0.50",
                    "poc": "97.777000",
                    "val": "91.111000",
                    "vah": "109.999000",
                    "vwap": "98.00",
                    "total_volume": "10000.00",
                    "bin_count": 30,
                    "vp_position": "LOWER_VA",
                },
            },
            "pools": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "nearest_buy_side": [
                        {
                            "frame": "4h",
                            "pool_kind": "EQH",
                            "level_price": "103.00",
                            "touch_count": 2,
                            "distance_bps": "200.00",
                            "distance_atr": "1.10",
                        },
                        {
                            "frame": "1h",
                            "pool_kind": "SWING_PIVOT",
                            "level_price": "108.888",
                            "touch_count": 1,
                            "distance_bps": "800.00",
                            "distance_atr": "3.20",
                        },
                    ],
                    "nearest_sell_side": [
                        {
                            "frame": "1h",
                            "pool_kind": "EQL",
                            "level_price": "98.00",
                            "touch_count": 2,
                            "distance_bps": "150.00",
                            "distance_atr": "0.85",
                        },
                        {
                            "frame": "4h",
                            "pool_kind": "SWING_PIVOT",
                            "level_price": "92.222",
                            "touch_count": 1,
                            "distance_bps": "700.00",
                            "distance_atr": "2.90",
                        },
                    ],
                },
            },
            "flow": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {
                    "cvd_24h_ratio": "0.15",
                    "latest_1h_delta_ratio": "0.03",
                    "latest_1h_sfp_side": None,
                    "latest_1h_sfp_status": "NO_RAW_SFP",
                    "latest_1h_absorption_ratio": None,
                    "latest_1h_cvd_divergence_D": None,
                },
            },
            "activity": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"signed": "-0.24", "absolute": "0.24"},
            },
            "compression": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"variance": "0.02", "z": "1.50"},
            },
            "oi": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {
                    "lag5": {
                        "lag_ms": 300_000,
                        "status": "OK",
                        "start_ms": hour_end - 3_900_000,
                        "end_ms": hour_end - 300_000,
                        "receipt_ms": None,
                        "available_ms": stamp,
                        "age_ms": 360_000,
                        "base_asset": base_asset,
                        "delta_base": "12.5",
                    },
                    "lag15": {
                        "lag_ms": 900_000,
                        "status": "OK",
                        "start_ms": hour_end - 4_500_000,
                        "end_ms": hour_end - 900_000,
                        "receipt_ms": None,
                        "available_ms": stamp,
                        "age_ms": 960_000,
                        "base_asset": base_asset,
                        "delta_base": "18.25",
                    },
                },
            },
            "funding": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {"rate": "0.0001", "age_ms": 300_000},
            },
        },
    }


def make_query_response(card, context, *, reason=""):
    return {
        "schema": "S6_CONTEXT_QUERY_V1",
        "card_id": card["card_id"],
        "symbol": card["symbol"],
        "as_of_ms": card["evaluation_receipt"]["source_published_venue_ms"],
        "account": "UNAVAILABLE",
        "market_status": card["market_status"],
        "context": context,
        "reason": reason,
    }


def div_titles(rendered):
    return [
        el["text"]["content"].strip("*")
        for el in rendered["elements"]
        if el["tag"] == "div" and el["text"]["tag"] == "lark_md"
    ]


def v2_body(rendered):
    for idx, el in enumerate(rendered["elements"]):
        if el["tag"] == "div" and el["text"]["content"] == "**行情雷达 V2 · 扫描时观察**":
            return rendered["elements"][idx + 1]["text"]["content"]
    raise AssertionError("V2 block missing")


@pytest.mark.parametrize("status", ["NO_SETUP", "WATCH", "EXECUTABLE", "INVALID", "SOURCE_BLOCKED", "NOT_EVALUATED"])
@pytest.mark.parametrize("lane", ["SYNTHETIC_QA_ONLY", "PERSONAL_PUBLIC_MARKET_GENUINE"])
def test_render_v1_byte_identical_and_v2_insertion_preserves_all_b2_fields(write_card, status, lane):
    card = write_card(status=status, lane=lane)
    card_copy = deepcopy(card)
    v1 = render_card(card)
    assert v1 == render_card(card, market_context=None)
    assert card == card_copy

    ns = "LIVE_PUBLIC" if lane == "PERSONAL_PUBLIC_MARKET_GENUINE" else "RESEARCH_OFFLINE"
    basis = "DURABLE_PUBLICATION" if lane == "PERSONAL_PUBLIC_MARKET_GENUINE" else "SYNTHETIC"
    resp = make_query_response(card, make_market_context(card, namespace=ns, basis=basis))
    resp_copy = deepcopy(resp)
    v2 = render_card(card, market_context=resp)
    assert card == card_copy and resp == resp_copy

    # Header and footer are preserved verbatim.
    assert v2["header"] == v1["header"]
    assert v2["elements"][-1] == v1["elements"][-1]

    # Exactly one V2 section inserted immediately before "时间与新鲜度", all other elements verbatim.
    titles_v1 = div_titles(v1)
    titles_v2 = div_titles(v2)
    fresh_idx_v1 = titles_v1.index("时间与新鲜度")
    fresh_idx_v2 = titles_v2.index("时间与新鲜度")
    assert fresh_idx_v2 == fresh_idx_v1 + 1
    assert titles_v2[fresh_idx_v2 - 1] == "行情雷达 V2 · 扫描时观察"
    assert v2["elements"][: fresh_idx_v1 * 2] == v1["elements"][: fresh_idx_v1 * 2]
    assert v2["elements"][fresh_idx_v2 * 2 :] == v1["elements"][fresh_idx_v1 * 2 :]

    if lane == "SYNTHETIC_QA_ONLY":
        assert "演练 SYNTHETIC" in titles_v2
        assert v2["header"]["title"]["content"].startswith("演练 · ")
    assert "账户：UNAVAILABLE" in v2_body(v2)


def test_render_v2_rejects_mismatched_or_invalid_query_response(write_card):
    card = write_card(status="WATCH", lane="SYNTHETIC_QA_ONLY")
    valid = make_query_response(card, make_market_context(card))

    wrong_card = deepcopy(valid)
    wrong_card["card_id"] = "f" * 64
    wrong_status = deepcopy(valid)
    wrong_status["market_status"] = "NO_SETUP"
    wrong_account = deepcopy(valid)
    wrong_account["account"] = "AVAILABLE"
    wrong_lane = make_query_response(card, make_market_context(card, namespace="LIVE_PUBLIC", basis="DURABLE_PUBLICATION"))
    archive_ctx = make_query_response(card, make_market_context(card, namespace="RESEARCH_OFFLINE", basis="ARCHIVE_FINAL_BAR"))

    for bad in (wrong_card, wrong_status, wrong_account, wrong_lane, archive_ctx, {"schema": "WRONG"}):
        with pytest.raises(BridgeError, match="^CONTEXT_INVALID$"):
            render_card(card, market_context=bad)


def test_render_v2_ux_details_pools_vp_sweep_oi_and_prohibited_claims(write_card):
    card = write_card(symbol="BTCUSDT", status="EXECUTABLE", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    ctx = make_market_context(card, namespace="LIVE_PUBLIC", basis="DURABLE_PUBLICATION")
    ctx["features"]["flow"]["values"]["latest_1h_sfp_side"] = "SHORT"
    ctx["features"]["flow"]["values"]["latest_1h_sfp_status"] = "SFP_CONFIRMED"
    rendered = render_card(card, market_context=make_query_response(card, ctx))
    text = v2_body(rendered)

    assert "1日上行 / 4小时震荡" in text
    assert "上方潜在流动性位 103" in text and "下方 98" in text
    assert "由已确认摆动点估计，非挂单" in text
    # Second pool levels must NOT appear (at most 1 nearest per side).
    assert "108.888" not in text and "92.222" not in text
    # 7d VP displayed with literal label; 14d VP numbers excluded.
    assert "7日估算成交分布：POC 100，价值区 98–102" in text
    assert "来自5分钟K线，非逐笔成交" in text
    assert "97.777" not in text and "109.999" not in text
    # Activity, compression, sweep proxy, and proxy disclaimer.
    assert "小时主动买卖不平衡绝对值 0.24（净值 -0.24）" in text
    assert "5分钟买卖占比方差低于过去基准（z=+1.5）" in text
    assert "已收盘小时线扫过并收回上方水平（形态代理）" in text
    assert "仅为成交方向代理，无法识别强平" in text
    # Both +5m/+15m OI and funding displayed.
    assert "+5m BTC +12.5" in text and "+15m BTC +18.25" in text
    assert "资金费率：已结算 +0.01%" in text
    assert "持久公开快照（LIVE_PUBLIC / DURABLE_PUBLICATION）" in text
    assert "扫描时数据年龄 60000 ms；当前新鲜度未知。账户：UNAVAILABLE。" in text
    for forbidden in ("实际 L2", "订单簿挂单", "强平概率", "建议下单"):
        assert forbidden not in text

    # Test LONG sweep wording and compression z < 0 and z == 0.
    ctx_long = deepcopy(ctx)
    ctx_long["features"]["flow"]["values"]["latest_1h_sfp_side"] = "LONG"
    ctx_long["features"]["compression"]["values"]["z"] = "-1.25"
    text_long = v2_body(render_card(card, market_context=make_query_response(card, ctx_long)))
    assert "已收盘小时线扫过并收回下方水平（形态代理）" in text_long
    assert "5分钟买卖占比方差高于过去基准" in text_long

    ctx_zero = deepcopy(ctx)
    ctx_zero["features"]["compression"]["values"]["z"] = "0"
    text_zero = v2_body(render_card(card, market_context=make_query_response(card, ctx_zero)))
    assert "5分钟买卖占比方差与过去基准接近" in text_zero


def test_render_v2_oi_single_lag_failure_stale_unit_and_feature_errors(write_card):
    card = write_card(symbol="ETHUSDT", status="WATCH")

    # lag5 STALE while lag15 is OK: NEVER substitute lag15 under +5m label; keep taker-only fallback.
    ctx_stale5 = make_market_context(card)
    ctx_stale5["context_status"] = "PARTIAL"
    ctx_stale5["context_reason"] = "oi"
    lag5 = ctx_stale5["features"]["oi"]["values"]["lag5"]
    lag5["status"] = "STALE"
    lag5["delta_base"] = None
    lag5["age_ms"] = 720_000  # 12 minutes
    lag5["available_ms"] = None
    text_stale5 = v2_body(render_card(card, market_context=make_query_response(card, ctx_stale5)))
    assert "+5m 持仓量已过期（扫描时距观测12分钟），主视图仅显示成交流" in text_stale5
    assert "+15m 敏感性对照 ETH +18.25" in text_stale5
    assert "+5m ETH" not in text_stale5

    # lag5 OK while lag15 VOLUME_VIOLATION + funding STALE + regime/activity/compression failures.
    ctx_lag15_bad = make_market_context(card)
    ctx_lag15_bad["context_status"] = "PARTIAL"
    ctx_lag15_bad["context_reason"] = "regime"
    lag15_bad = ctx_lag15_bad["features"]["oi"]["values"]["lag15"]
    lag15_bad["status"] = "VOLUME_VIOLATION"
    lag15_bad["delta_base"] = None
    lag15_bad["available_ms"] = None
    for bname, bstatus, breason in (
        ("regime", "FEATURE_WARMUP", "FEATURE_WARMUP:4h"),
        ("activity", "DATA_UNAVAILABLE", "MISSING_TAKER_VOLUME"),
        ("compression", "DATA_UNAVAILABLE", "FLAT_BASELINE"),
        ("funding", "STALE", "FUNDING_STALE"),
    ):
        ctx_lag15_bad["features"][bname]["status"] = bstatus
        ctx_lag15_bad["features"][bname]["reason"] = breason
        ctx_lag15_bad["features"][bname]["available_ms"] = None
        ctx_lag15_bad["features"][bname]["values"] = None
    text_lag15_bad = v2_body(render_card(card, market_context=make_query_response(card, ctx_lag15_bad)))
    assert "+5m ETH +12.5" in text_lag15_bad
    assert "+15m 持仓变化超出成交量上界" in text_lag15_bad
    assert "4h 热身不足" in text_lag15_bad
    assert "缺少主动买量字段" in text_lag15_bad
    assert "24小时基线方差为零" in text_lag15_bad
    assert "资金费率：资料不足（已过期：资金费率已过期）" in text_lag15_bad

    # Both UNIT_UNKNOWN + funding DATA_UNAVAILABLE + VP7 ZERO_VOLUME_WINDOW + pools DATA_GAP:1h + flow warmup.
    ctx_errs = make_market_context(card)
    ctx_errs["context_status"] = "PARTIAL"
    ctx_errs["context_reason"] = "vp7"
    for name in ("vp7", "pools", "flow", "funding"):
        ctx_errs["features"][name]["available_ms"] = None
        ctx_errs["features"][name]["values"] = None
    ctx_errs["features"]["vp7"]["status"] = "ZERO_VOLUME_WINDOW"
    ctx_errs["features"]["vp7"]["reason"] = "ZERO_VOLUME_WINDOW"
    ctx_errs["features"]["pools"]["status"] = "DATA_GAP"
    ctx_errs["features"]["pools"]["reason"] = "DATA_GAP:1h"
    ctx_errs["features"]["flow"]["status"] = "FEATURE_WARMUP"
    ctx_errs["features"]["flow"]["reason"] = "FEATURE_WARMUP:1h"
    ctx_errs["features"]["funding"]["status"] = "DATA_UNAVAILABLE"
    ctx_errs["features"]["funding"]["reason"] = "NO_SETTLED_FUNDING"
    ctx_errs["features"]["oi"]["status"] = "DATA_UNAVAILABLE"
    ctx_errs["features"]["oi"]["reason"] = "UNIT_UNKNOWN"
    ctx_errs["features"]["oi"]["available_ms"] = None
    for lag in ctx_errs["features"]["oi"]["values"].values():
        lag["status"] = "UNIT_UNKNOWN"
        lag["delta_base"] = None
        lag["base_asset"] = None
        lag["available_ms"] = None
        lag["age_ms"] = None
    text_errs = v2_body(render_card(card, market_context=make_query_response(card, ctx_errs)))
    assert "成交量为零，无法计算" in text_errs
    assert "K线缺口（1h）" in text_errs
    assert "资料不足（1h 热身不足）" in text_errs
    assert "持仓量：单位未核实，仅显示成交流" in text_errs
    assert "资金费率：暂无已结算数据" in text_errs

    # POC_AMBIGUOUS label check.
    ctx_poc = make_market_context(card)
    ctx_poc["context_status"] = "PARTIAL"
    ctx_poc["context_reason"] = "vp7"
    ctx_poc["features"]["vp7"]["status"] = "POC_AMBIGUOUS"
    ctx_poc["features"]["vp7"]["reason"] = "POC_AMBIGUOUS"
    ctx_poc["features"]["vp7"]["available_ms"] = None
    ctx_poc["features"]["vp7"]["values"] = None
    assert "成交峰值并列" in v2_body(render_card(card, market_context=make_query_response(card, ctx_poc)))


@pytest.mark.parametrize("reason", ["CONTEXT_ABSENT", "UNVERIFIED_BINDING", "CONTEXT_INVALID", "SOURCE_UNAVAILABLE"])
def test_render_v2_absent_or_error_sidecar_leaves_single_line_and_keeps_b2(write_card, reason):
    card = write_card(status="WATCH", lane="SYNTHETIC_QA_ONLY")
    resp = make_query_response(card, None, reason=reason)
    if reason == "UNVERIFIED_BINDING":
        card["evaluation_receipt"] = {"source_lane": "SYNTHETIC_QA_ONLY"}
        resp["as_of_ms"] = None
    rendered = render_card(card, market_context=resp)
    body = v2_body(rendered)
    assert body.count("\n") == 0
    assert reason in body and "账户：UNAVAILABLE" in body
    all_text = json.dumps(rendered, ensure_ascii=False)
    assert "FIRST_REASON、SECOND_REASON" in all_text and "93.9900" in all_text


def test_rounding_half_even_nonzero_protection_markup_escaping_and_decimal_invariance(write_card):
    assert format_human_decimal("100.000000") == "100"
    assert format_human_decimal("1.0000025") == "约 1.000002"
    assert format_human_decimal("1.0000035") == "约 1.000004"
    assert format_human_decimal("-1.0000025") == "约 -1.000002"
    assert format_human_decimal("0.0000004") == "约小于 0.000001（非零）"
    assert format_human_decimal("0.0000005") == "约小于 0.000001（非零）"
    assert format_human_decimal("-0.0000004", signed=True) == "约负微小值（非零，绝对值小于 0.000001）"
    assert format_human_decimal("0.0000") == "0"

    adversarial = "**bold** <at id=all> [link](https://evil) `code` ~~x~~\nline2"
    escaped = escape_feishu_markup(adversarial)
    assert "<at" not in escaped and "**" not in escaped and "[link]" not in escaped and "\n" not in escaped
    assert "\\*" in escaped and "&lt;at" in escaped and "\\[link\\]" in escaped

    card = write_card(status="WATCH")
    ctx = make_market_context(card)
    ctx["context_status"] = "PARTIAL"
    ctx["context_reason"] = "flow"
    ctx["features"]["flow"]["status"] = "INVALID_INPUT"
    ctx["features"]["flow"]["reason"] = adversarial
    ctx["features"]["flow"]["available_ms"] = None
    ctx["features"]["flow"]["values"] = None
    ctx["features"]["vp7"]["values"]["poc"] = "100.0000025"
    ctx["features"]["activity"]["values"]["signed"] = "0.0000004"

    resp = make_query_response(card, ctx)
    baseline = render_card(card, market_context=resp)
    body = v2_body(baseline)
    assert "POC 约 100.000002" in body
    assert "约正微小值（非零，小于 0.000001）" in body
    assert "<at" not in body and "**bold**" not in body

    with localcontext(Context(prec=6, rounding=ROUND_DOWN)):
        perturbed = render_card(card, market_context=resp)
    assert perturbed == baseline


def test_render_v2_preserves_mtf_hierarchy_compact_bounds_and_determinism(write_card):
    card = write_card(symbol="BTCUSDT", status="WATCH", lane="SYNTHETIC_QA_ONLY")
    card["reasons"] = ["INDEPENDENT_15M_PENDING"]
    card["watch_proximity_usdt"] = "12.50"
    resp = make_query_response(card, make_market_context(card))
    card_copy, resp_copy = deepcopy(card), deepcopy(resp)

    v1 = render_card(card)
    v2 = render_card(card, market_context=resp)
    assert card == card_copy and resp == resp_copy
    assert len(v1["elements"]) == 11 and len(v2["elements"]) == 13
    assert all(el.get("tag") not in {"action", "button"} for el in v2["elements"])

    titles = div_titles(v2)
    assert titles == [
        "演练 SYNTHETIC",
        "速览 · 扫描时观测",
        "行情侧计划",
        "多周期结构",
        "行情雷达 V2 · 扫描时观察",
        "时间与新鲜度",
    ]
    mtf_body = v2["elements"][titles.index("多周期结构") * 2 + 1]["text"]["content"]
    assert [line.split("：", 1)[0] for line in mtf_body.splitlines()] == [
        "1D 背景", "4H 状态", "1H 形态", "15m 触发", "5m 可执行性"
    ]
    assert "待独立15m收盘确认" in mtf_body
    assert "未达合格（WATCH，观察/受阻）" in mtf_body
    assert render_card(card, market_context=resp) == v2


def test_render_card_a_independent_of_card_b_absence(private_state, write_card):
    card = write_card(symbol="ETHUSDT", status="NO_SETUP", lane="SYNTHETIC_QA_ONLY")
    assert not (private_state / "radar-v2" / "analysis.sqlite").exists()
    rendered = render_card(card)
    assert rendered["header"]["title"]["content"] == "演练 · ETHUSDT · 无入场形态 · NO_SETUP"
    assert card["card_id"] in rendered["elements"][-1]["elements"][0]["content"]
