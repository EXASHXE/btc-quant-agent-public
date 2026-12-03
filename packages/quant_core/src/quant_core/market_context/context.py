"""Top-level pure builder for QUANT_MARKET_CONTEXT_V1 (algorithm S6.1)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from .contracts import (
    ALGORITHM_VERSION,
    ATR_EXTENSION_SCHEMA,
    ATR_FRAMES,
    ATR_MIN_BARS,
    ATR_PERIOD,
    ATR_UNIT,
    BASES,
    FEATURE_ORDER,
    FRAME_ORDER,
    FRAMES_MS,
    NAMESPACES,
    RETAINED_COUNTS,
    SCHEMA_VERSION,
    SYMBOLS,
    AtrFrameValueV1,
    CausalAtrExtensionV1,
    CoverageV1,
    FundingPoint,
    MarketContextV1,
    OhlcvBar,
    OiPoint,
    _DomainError,
    exact,
    format_decimal,
    require_decimal,
    require_digest,
    require_int,
    require_timestamp,
    validate_funding_point_structure,
    validate_ohlcv_bar,
    validate_oi_point_structure,
)
from .orderflow_proxy import (
    evaluate_activity,
    evaluate_compression,
    evaluate_flow,
    evaluate_funding,
    evaluate_oi,
)
from .primitives import atr14_series, contiguous_suffix
from .structure import (
    compute_liquidity_pools,
    evaluate_pool_map,
    evaluate_regime,
    nearest_pools,
)
from .volume_profile import RollingVpAccumulator, compute_rolling_vp, vp_bin_width

_TEN_THOUSAND = Decimal(10_000)


def _block(
    *,
    status: str,
    reason: str,
    event_ms: int,
    available_ms: int | None,
    basis: str,
    values: Any,
) -> dict[str, Any]:
    if status == "OK":
        return {
            "status": "OK",
            "reason": "",
            "event_ms": event_ms,
            "available_ms": available_ms,
            "basis": basis,
            "values": values,
        }
    return {
        "status": status,
        "reason": reason,
        "event_ms": event_ms,
        "available_ms": None,
        "basis": basis,
        "values": None,
    }


def _status_for_reason(reason: str) -> str:
    if reason.startswith("DATA_GAP"):
        return "DATA_GAP"
    if reason.startswith("FEATURE_WARMUP"):
        return "FEATURE_WARMUP"
    if reason.startswith("INVALID_ATR") or reason in (
        "INVALID_ATR_OR_TICK",
        "INVALID_VP_BIN_WIDTH",
        "VP_INPUT_PRECISION_UNSUPPORTED",
    ):
        return "INVALID_INPUT"
    if reason == "ZERO_VOLUME_WINDOW":
        return "ZERO_VOLUME_WINDOW"
    if reason == "POC_AMBIGUOUS":
        return "POC_AMBIGUOUS"
    return "DATA_UNAVAILABLE"


def _require_window(
    frame: str,
    suffix: tuple[OhlcvBar, ...],
    has_gap: bool,
    caller_issue: str,
    required: int,
) -> tuple[tuple[OhlcvBar, ...] | None, str | None, str | None]:
    """Return ``(bars, None, None)`` if complete, else ``(None, status, reason)``."""
    if len(suffix) >= required:
        return suffix[-required:], None, None
    if has_gap or caller_issue.startswith("DATA_GAP"):
        reason = caller_issue if caller_issue.startswith("DATA_GAP") else f"DATA_GAP:{frame}"
        return None, "DATA_GAP", reason
    reason = caller_issue if caller_issue.startswith("FEATURE_WARMUP") else f"FEATURE_WARMUP:{frame}"
    return None, "FEATURE_WARMUP", reason


def _build_vp_block(
    *,
    window_bars: int,
    end_ms: int,
    as_of_ms: int,
    namespace: str,
    generation: int,
    tick: Decimal,
    h4_suffix: tuple[OhlcvBar, ...],
    h4_gap: bool,
    h4_issue: str,
    m5_suffix: tuple[OhlcvBar, ...],
    m5_gap: bool,
    m5_issue: str,
    accumulator: RollingVpAccumulator | None,
) -> dict[str, Any]:
    h4_bars, err_status, err_reason = _require_window("4h", h4_suffix, h4_gap, h4_issue, 90)
    if h4_bars is None:
        assert err_status is not None and err_reason is not None
        return _block(
            status=err_status,
            reason=err_reason,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )

    m5_bars, err_status, err_reason = _require_window(
        "5m", m5_suffix, m5_gap, m5_issue, window_bars
    )
    if m5_bars is None:
        assert err_status is not None and err_reason is not None
        return _block(
            status=err_status,
            reason=err_reason,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )

    atr = atr14_series(h4_bars)[-1]
    if atr <= 0:
        return _block(
            status="INVALID_INPUT",
            reason="INVALID_ATR:4h",
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )

    try:
        delta = vp_bin_width(atr, tick)
        if accumulator is not None:
            vp_res = accumulator.compute(
                m5_bars,
                delta,
                tick,
                namespace=namespace,
                generation=generation,
                as_of_ms=as_of_ms,
            )
        else:
            vp_res = compute_rolling_vp(m5_bars, delta, tick)
    except _DomainError as exc:
        return _block(
            status="INVALID_INPUT",
            reason=exc.reason,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )

    if vp_res.status != "OK":
        return _block(
            status=_status_for_reason(vp_res.status),
            reason=vp_res.status,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )

    assert vp_res.bin_width is not None and vp_res.poc is not None
    assert vp_res.val is not None and vp_res.vah is not None
    assert vp_res.vwap is not None and vp_res.total_volume is not None
    assert vp_res.vp_position is not None

    avail_ms = max(bar.available_ms for bar in (*h4_bars, *m5_bars))
    return _block(
        status="OK",
        reason="",
        event_ms=end_ms,
        available_ms=avail_ms,
        basis="ESTIMATED_OHLCV_PROXY",
        values={
            "window_bars_5m": window_bars,
            "bin_width": format_decimal(vp_res.bin_width),
            "poc": format_decimal(vp_res.poc),
            "val": format_decimal(vp_res.val),
            "vah": format_decimal(vp_res.vah),
            "vwap": format_decimal(vp_res.vwap),
            "total_volume": format_decimal(vp_res.total_volume),
            "bin_count": vp_res.bin_count,
            "vp_position": vp_res.vp_position,
        },
    )


@exact
def build_market_context(
    *,
    symbol: str,
    namespace: str,
    basis: str,
    as_of_ms: int,
    end_ms: int,
    source_sha: str,
    generation: int,
    bars: Mapping[str, Sequence[OhlcvBar]],
    issues: Mapping[str, str],
    tick: Decimal,
    oi: Sequence[OiPoint] = (),
    funding: Sequence[FundingPoint] = (),
    accumulator: RollingVpAccumulator | None = None,
    symbols: tuple[str, ...] = SYMBOLS,
) -> MarketContextV1:
    """Build deterministic, pure, JSON-ready MarketContextV1 (algorithm S6.1)."""
    # 1. Validate call-level identity, lane consistency, clocks, and parameter types.
    if not isinstance(symbol, str) or symbol not in symbols:
        raise ValueError("INVALID_INPUT")
    if not isinstance(namespace, str) or namespace not in NAMESPACES:
        raise ValueError("INVALID_INPUT")
    if not isinstance(basis, str) or basis not in BASES:
        raise ValueError("INVALID_INPUT")
    if namespace == "LIVE_PUBLIC" and basis != "DURABLE_PUBLICATION":
        raise ValueError("INVALID_INPUT")
    if namespace == "RESEARCH_OFFLINE" and basis not in ("ARCHIVE_FINAL_BAR", "SYNTHETIC"):
        raise ValueError("INVALID_INPUT")

    require_timestamp(as_of_ms)
    require_timestamp(end_ms)
    if end_ms > as_of_ms or end_ms % FRAMES_MS["5m"] != 0:
        raise ValueError("INVALID_INPUT")

    require_digest(source_sha)
    require_int(generation, minimum=0)

    tick_d = require_decimal(tick)
    assert tick_d is not None
    if tick_d <= 0:
        raise ValueError("INVALID_INPUT")

    if not isinstance(bars, Mapping) or not isinstance(issues, Mapping):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    for frame in bars:
        if frame not in FRAMES_MS:
            raise ValueError("INVALID_INPUT")
    validated_issues: dict[str, str] = {}
    for frame, reason in issues.items():
        if frame not in FRAMES_MS or not isinstance(reason, str):
            raise ValueError("INVALID_INPUT")
        validated_issues[frame] = reason

    if accumulator is not None and not isinstance(accumulator, RollingVpAccumulator):
        raise ValueError("INVALID_INPUT")

    if isinstance(oi, (str, bytes)) or isinstance(funding, (str, bytes)):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004

    # 2. Validate structural integrity and strictly-increasing open_ms on all bar streams.
    validated_bars: dict[str, tuple[OhlcvBar, ...]] = {}
    for frame in FRAME_ORDER:
        raw_seq = bars.get(frame, ())
        if isinstance(raw_seq, (str, bytes)):
            raise ValueError("INVALID_INPUT")  # noqa: TRY004
        prev_open = -1
        checked: list[OhlcvBar] = []
        for raw_bar in raw_seq:
            bar = validate_ohlcv_bar(
                raw_bar,
                expected_symbol=symbol,
                expected_frame=frame,
                basis=basis,
            )
            if bar.open_ms <= prev_open:
                raise ValueError("INVALID_INPUT")
            prev_open = bar.open_ms
            checked.append(bar)
        validated_bars[frame] = tuple(checked)

    # 3. Validate structural integrity of OI and funding inputs.
    validated_oi = tuple(
        validate_oi_point_structure(pt, expected_symbol=symbol) for pt in oi
    )
    validated_funding = tuple(
        validate_funding_point_structure(pt, expected_symbol=symbol) for pt in funding
    )

    # 4. Causal filtering and contiguous suffix extraction at E for each frame.
    suffix_at_e: dict[str, tuple[OhlcvBar, ...]] = {}
    gap_at_e: dict[str, bool] = {}
    eligible_at_t: dict[str, tuple[OhlcvBar, ...]] = {}
    candle_completeness: dict[str, CoverageV1] = {}

    for frame in FRAME_ORDER:
        width = FRAMES_MS[frame]
        expected_count = RETAINED_COUNTS[frame]
        frame_end = (end_ms // width) * width
        # Never bisect on availability_ms (late receipts / backfill can invert order).
        visible_for_frame = tuple(
            bar
            for bar in validated_bars[frame]
            if bar.close_ms <= frame_end and bar.available_ms <= as_of_ms
        )
        eligible_at_t[frame] = visible_for_frame
        suffix, has_gap = contiguous_suffix(visible_for_frame, frame_end, width, expected_count)
        suffix_at_e[frame] = suffix
        gap_at_e[frame] = has_gap

        caller_issue = validated_issues.get(frame, "")
        observed = len(suffix)
        watermark_ms = suffix[-1].close_ms if suffix else None
        if observed == expected_count and not caller_issue:
            cov_reason = ""
        elif observed == expected_count and caller_issue:
            cov_reason = caller_issue
        elif has_gap or caller_issue.startswith("DATA_GAP"):
            cov_reason = caller_issue if caller_issue.startswith("DATA_GAP") else f"DATA_GAP:{frame}"
        else:
            cov_reason = caller_issue if caller_issue else f"FEATURE_WARMUP:{frame}"

        candle_completeness[frame] = {
            "expected": expected_count,
            "observed": observed,
            "watermark_ms": watermark_ms,
            "reason": cov_reason,
        }

    # Hourly trigger boundary H = floor(E / 1h) * 1h.
    hour_ms = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    m5_at_h_eligible = tuple(
        bar
        for bar in validated_bars["5m"]
        if bar.close_ms <= hour_ms and bar.available_ms <= as_of_ms
    )
    m5_suffix_h, m5_gap_h = contiguous_suffix(m5_at_h_eligible, hour_ms, FRAMES_MS["5m"], 12)

    # 5. Block 1: regime (at E).
    d1_bars, d1_status, d1_reason = _require_window(
        "1d", suffix_at_e["1d"], gap_at_e["1d"], validated_issues.get("1d", ""), 45
    )
    if d1_bars is None:
        assert d1_status is not None and d1_reason is not None
        regime_block = _block(
            status=d1_status,
            reason=d1_reason,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )
    else:
        h4_bars_reg, h4_status, h4_reason = _require_window(
            "4h", suffix_at_e["4h"], gap_at_e["4h"], validated_issues.get("4h", ""), 90
        )
        if h4_bars_reg is None:
            assert h4_status is not None and h4_reason is not None
            regime_block = _block(
                status=h4_status,
                reason=h4_reason,
                event_ms=end_ms,
                available_ms=None,
                basis="ESTIMATED_OHLCV_PROXY",
                values=None,
            )
        else:
            reg_status, reg_reason, reg_value = evaluate_regime(d1_bars, h4_bars_reg)
            if reg_status == "OK":
                assert reg_value is not None
                reg_avail = max(bar.available_ms for bar in (*d1_bars, *h4_bars_reg))
                regime_block = _block(
                    status="OK",
                    reason="",
                    event_ms=end_ms,
                    available_ms=reg_avail,
                    basis="ESTIMATED_OHLCV_PROXY",
                    values={"regime_1d_4h": reg_value},
                )
            else:
                regime_block = _block(
                    status=reg_status,
                    reason=reg_reason,
                    event_ms=end_ms,
                    available_ms=None,
                    basis="ESTIMATED_OHLCV_PROXY",
                    values=None,
                )

    # 6. Blocks 2 & 3: vp7 (2016) and vp14 (4032) at E.
    vp7_block = _build_vp_block(
        window_bars=2016,
        end_ms=end_ms,
        as_of_ms=as_of_ms,
        namespace=namespace,
        generation=generation,
        tick=tick_d,
        h4_suffix=suffix_at_e["4h"],
        h4_gap=gap_at_e["4h"],
        h4_issue=validated_issues.get("4h", ""),
        m5_suffix=suffix_at_e["5m"],
        m5_gap=gap_at_e["5m"],
        m5_issue=validated_issues.get("5m", ""),
        accumulator=accumulator,
    )
    vp14_block = _build_vp_block(
        window_bars=4032,
        end_ms=end_ms,
        as_of_ms=as_of_ms,
        namespace=namespace,
        generation=generation,
        tick=tick_d,
        h4_suffix=suffix_at_e["4h"],
        h4_gap=gap_at_e["4h"],
        h4_issue=validated_issues.get("4h", ""),
        m5_suffix=suffix_at_e["5m"],
        m5_gap=gap_at_e["5m"],
        m5_issue=validated_issues.get("5m", ""),
        accumulator=accumulator,
    )

    # 7. Block 4: pools (at H). Also prepares pool_map for flow.
    h1_suffix = suffix_at_e["1h"]
    h1_gap = gap_at_e["1h"]
    h1_issue = validated_issues.get("1h", "")
    h4_suffix = suffix_at_e["4h"]
    h4_gap = gap_at_e["4h"]
    h4_issue = validated_issues.get("4h", "")

    pool_map: dict[str, Any]
    h4_bars_for_pools: tuple[OhlcvBar, ...] | None = None
    if not h1_suffix:
        _, h1_err_status, h1_err_reason = _require_window("1h", h1_suffix, h1_gap, h1_issue, 168)
        assert h1_err_status is not None and h1_err_reason is not None
        pool_map = {"status": h1_err_reason}
        pools_block = _block(
            status=h1_err_status,
            reason=h1_err_reason,
            event_ms=hour_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_PROXY",
            values=None,
        )
    else:
        h4_p, h4_err_status, h4_err_reason = _require_window("4h", h4_suffix, h4_gap, h4_issue, 90)
        if h4_p is None:
            assert h4_err_status is not None and h4_err_reason is not None
            pool_map = {"status": h4_err_reason}
            pools_block = _block(
                status=h4_err_status,
                reason=h4_err_reason,
                event_ms=hour_ms,
                available_ms=None,
                basis="ESTIMATED_OHLCV_PROXY",
                values=None,
            )
        else:
            h1_p, h1_err_status, h1_err_reason = _require_window(
                "1h", h1_suffix, h1_gap, h1_issue, 168
            )
            if h1_p is None:
                assert h1_err_status is not None and h1_err_reason is not None
                pool_map = {"status": h1_err_reason}
                pools_block = _block(
                    status=h1_err_status,
                    reason=h1_err_reason,
                    event_ms=hour_ms,
                    available_ms=None,
                    basis="ESTIMATED_OHLCV_PROXY",
                    values=None,
                )
            else:
                h4_bars_for_pools = h4_p
                pool_map = evaluate_pool_map(symbol, h4_p, h1_p)
                if pool_map["status"] != "OK":
                    pools_block = _block(
                        status=_status_for_reason(pool_map["status"]),
                        reason=pool_map["status"],
                        event_ms=hour_ms,
                        available_ms=None,
                        basis="ESTIMATED_OHLCV_PROXY",
                        values=None,
                    )
                else:
                    hour_bar = h1_p[-1]
                    try:
                        active_pools = compute_liquidity_pools(symbol, h4_p, h1_p, hour_bar.close_ms)
                    except _DomainError as exc:
                        pools_block = _block(
                            status=_status_for_reason(exc.reason),
                            reason=exc.reason,
                            event_ms=hour_ms,
                            available_ms=None,
                            basis="ESTIMATED_OHLCV_PROXY",
                            values=None,
                        )
                    else:
                        atr_trig: Decimal = pool_map["atr_trig"]
                        buy_levels = [
                            {
                                "frame": pool.frame,
                                "pool_kind": pool.pool_kind,
                                "level_price": format_decimal(pool.level_price),
                                "touch_count": pool.touch_count,
                                "distance_bps": format_decimal(
                                    abs(pool.level_price - hour_bar.close)
                                    * _TEN_THOUSAND
                                    / hour_bar.close
                                ),
                                "distance_atr": format_decimal(
                                    abs(pool.level_price - hour_bar.close) / atr_trig
                                ),
                            }
                            for pool in nearest_pools(active_pools, "BUY_SIDE", hour_bar.close)[:2]
                        ]
                        sell_levels = [
                            {
                                "frame": pool.frame,
                                "pool_kind": pool.pool_kind,
                                "level_price": format_decimal(pool.level_price),
                                "touch_count": pool.touch_count,
                                "distance_bps": format_decimal(
                                    abs(pool.level_price - hour_bar.close)
                                    * _TEN_THOUSAND
                                    / hour_bar.close
                                ),
                                "distance_atr": format_decimal(
                                    abs(pool.level_price - hour_bar.close) / atr_trig
                                ),
                            }
                            for pool in nearest_pools(active_pools, "SELL_SIDE", hour_bar.close)[:2]
                        ]
                        pools_avail = max(bar.available_ms for bar in (*h4_p, *h1_p))
                        pools_block = _block(
                            status="OK",
                            reason="",
                            event_ms=hour_ms,
                            available_ms=pools_avail,
                            basis="ESTIMATED_OHLCV_PROXY",
                            values={
                                "nearest_buy_side": buy_levels,
                                "nearest_sell_side": sell_levels,
                            },
                        )

    # 8. Block 5: flow (at H).
    h1_flow, h1_f_status, h1_f_reason = _require_window("1h", h1_suffix, h1_gap, h1_issue, 168)
    if h1_flow is None:
        assert h1_f_status is not None and h1_f_reason is not None
        flow_block = _block(
            status=h1_f_status,
            reason=h1_f_reason,
            event_ms=hour_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=None,
        )
    elif len(m5_suffix_h) < 12:
        # Match RC2 CvdAbsorptionFactor exact reason string DATA_GAP:5m.
        flow_block = _block(
            status="DATA_GAP",
            reason="DATA_GAP:5m",
            event_ms=hour_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=None,
        )
    else:
        sub_12 = m5_suffix_h[-12:]
        flow_status, flow_reason, flow_values = evaluate_flow(h1_flow, sub_12, pool_map, tick_d)
        if flow_status == "OK":
            contributing = (
                (*h4_bars_for_pools, *h1_flow, *sub_12)
                if pool_map["status"] == "OK" and h4_bars_for_pools is not None
                else (*h1_flow, *sub_12)
            )
            flow_avail = max(bar.available_ms for bar in contributing)
            flow_block = _block(
                status="OK",
                reason="",
                event_ms=hour_ms,
                available_ms=flow_avail,
                basis="ESTIMATED_OHLCV_TAKER_PROXY",
                values=flow_values,
            )
        else:
            flow_block = _block(
                status=flow_status,
                reason=flow_reason,
                event_ms=hour_ms,
                available_ms=None,
                basis="ESTIMATED_OHLCV_TAKER_PROXY",
                values=None,
            )

    # 9. Block 6: activity (HYP-R2-01, at H, exact 12 5m bars ending at H).
    act_bars, act_err_status, act_err_reason = _require_window(
        "5m", m5_suffix_h, m5_gap_h, validated_issues.get("5m", ""), 12
    )
    if act_bars is None:
        assert act_err_status is not None and act_err_reason is not None
        activity_block = _block(
            status=act_err_status,
            reason=act_err_reason,
            event_ms=hour_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=None,
        )
    else:
        act_status, act_reason, act_values = evaluate_activity(act_bars)
        act_avail = max(bar.available_ms for bar in act_bars) if act_status == "OK" else None
        activity_block = _block(
            status=act_status,
            reason=act_reason,
            event_ms=hour_ms,
            available_ms=act_avail,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=act_values,
        )

    # 10. Block 7: compression (HYP-R1-01 / QR1-F01, at E, exact 336 contiguous 5m bars).
    comp_bars, comp_err_status, comp_err_reason = _require_window(
        "5m", suffix_at_e["5m"], gap_at_e["5m"], validated_issues.get("5m", ""), 336
    )
    if comp_bars is None:
        assert comp_err_status is not None and comp_err_reason is not None
        compression_block = _block(
            status=comp_err_status,
            reason=comp_err_reason,
            event_ms=end_ms,
            available_ms=None,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=None,
        )
    else:
        comp_status, comp_reason, comp_values = evaluate_compression(comp_bars)
        comp_avail = max(bar.available_ms for bar in comp_bars) if comp_status == "OK" else None
        compression_block = _block(
            status=comp_status,
            reason=comp_reason,
            event_ms=end_ms,
            available_ms=comp_avail,
            basis="ESTIMATED_OHLCV_TAKER_PROXY",
            values=comp_values,
        )

    # 11. Block 8: oi (QR1-F03 / S7D-F02, at H, separate +5m and +15m lag masks).
    oi_status, oi_reason, oi_avail, oi_values = evaluate_oi(
        symbol=symbol,
        namespace=namespace,
        hour_ms=hour_ms,
        as_of_ms=as_of_ms,
        oi_points=validated_oi,
        m5_bars=m5_at_h_eligible,
    )
    oi_block: dict[str, Any] = {
        "status": oi_status,
        "reason": "" if oi_status == "OK" else oi_reason,
        "event_ms": hour_ms,
        "available_ms": oi_avail if oi_status == "OK" else None,
        "basis": "EXCHANGE_REPORTED_AGGREGATE",
        "values": oi_values,
    }

    # 12. Block 9: funding (latest settled by E with effective availability <= T).
    fund_status, fund_reason, fund_event_ms, fund_avail, fund_values = evaluate_funding(
        namespace=namespace,
        end_ms=end_ms,
        as_of_ms=as_of_ms,
        funding_points=validated_funding,
    )
    funding_block = _block(
        status=fund_status,
        reason=fund_reason,
        event_ms=fund_event_ms,
        available_ms=fund_avail,
        basis="EXCHANGE_REPORTED_AGGREGATE",
        values=fund_values,
    )

    # 13. Assemble exact 9 feature blocks in schema order.
    features: dict[str, Any] = {
        "regime": regime_block,
        "vp7": vp7_block,
        "vp14": vp14_block,
        "pools": pools_block,
        "flow": flow_block,
        "activity": activity_block,
        "compression": compression_block,
        "oi": oi_block,
        "funding": funding_block,
    }

    # 14. Compute envelope available_at_ms, context_status, and context_reason.
    avail_stamps = [
        features[name]["available_ms"]
        for name in FEATURE_ORDER
        if features[name]["available_ms"] is not None
    ]
    available_at_ms = max(avail_stamps) if avail_stamps else None

    oi_both_ok = (
        oi_block["status"] == "OK"
        and oi_values["lag5"]["status"] == "OK"
        and oi_values["lag15"]["status"] == "OK"
    )

    def _is_fully_ok(name: str) -> bool:
        if name == "oi":
            return oi_both_ok
        return features[name]["status"] == "OK"

    any_ok = any(features[name]["status"] == "OK" for name in FEATURE_ORDER)
    first_failing = next((name for name in FEATURE_ORDER if not _is_fully_ok(name)), "")

    if first_failing == "":
        context_status = "OK"
        context_reason = ""
    elif any_ok:
        context_status = "PARTIAL"
        context_reason = first_failing
    else:
        context_status = "UNAVAILABLE"
        context_reason = first_failing

    return {
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "symbol": symbol,
        "namespace": namespace,
        "basis": basis,
        "as_of_ms": as_of_ms,
        "end_ms": end_ms,
        "available_at_ms": available_at_ms,
        "source_sha": source_sha,
        "generation": generation,
        "context_status": context_status,
        "context_reason": context_reason,
        "descriptive_only": True,
        "candle_completeness": candle_completeness,
        "features": features,
    }  # type: ignore[return-value]


@exact
def build_causal_atr_extension(
    *,
    symbol: str,
    namespace: str,
    basis: str,
    as_of_ms: int,
    end_ms: int,
    source_sha: str,
    generation: int,
    bars: Mapping[str, Sequence[OhlcvBar]],
    issues: Mapping[str, str],
    symbols: tuple[str, ...] = SYMBOLS,
) -> CausalAtrExtensionV1:
    """Build versioned causal 1H/4H Wilder ATR14 sidecar extension without altering MarketContextV1.

    Uses only finalized contiguous bars with ``bar.close_ms <= frame_end`` and
    ``bar.available_ms <= as_of_ms``. Future, late, gapped, insufficient (<15 bars),
    zero, or non-finite ATR values remain explicitly unavailable (``value=None``,
    ``available_ms=None``).
    """
    if not isinstance(symbol, str) or symbol not in symbols:
        raise ValueError("INVALID_INPUT")
    if not isinstance(namespace, str) or namespace not in NAMESPACES:
        raise ValueError("INVALID_INPUT")
    if not isinstance(basis, str) or basis not in BASES:
        raise ValueError("INVALID_INPUT")
    if namespace == "LIVE_PUBLIC" and basis != "DURABLE_PUBLICATION":
        raise ValueError("INVALID_INPUT")
    if namespace == "RESEARCH_OFFLINE" and basis not in ("ARCHIVE_FINAL_BAR", "SYNTHETIC"):
        raise ValueError("INVALID_INPUT")

    require_timestamp(as_of_ms)
    require_timestamp(end_ms)
    if end_ms > as_of_ms or end_ms % FRAMES_MS["5m"] != 0:
        raise ValueError("INVALID_INPUT")

    require_digest(source_sha)
    require_int(generation, minimum=0)

    if not isinstance(bars, Mapping) or not isinstance(issues, Mapping):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    for frame in bars:
        if frame not in FRAMES_MS:
            raise ValueError("INVALID_INPUT")
    validated_issues: dict[str, str] = {}
    for frame, reason in issues.items():
        if frame not in FRAMES_MS or not isinstance(reason, str):
            raise ValueError("INVALID_INPUT")
        validated_issues[frame] = reason

    frames_out: dict[str, AtrFrameValueV1] = {}
    for frame in ATR_FRAMES:
        raw_seq = bars.get(frame, ())
        if isinstance(raw_seq, (str, bytes)):
            raise ValueError("INVALID_INPUT")  # noqa: TRY004
        prev_open = -1
        checked: list[OhlcvBar] = []
        for raw_bar in raw_seq:
            bar = validate_ohlcv_bar(
                raw_bar,
                expected_symbol=symbol,
                expected_frame=frame,
                basis=basis,
            )
            if bar.open_ms <= prev_open:
                raise ValueError("INVALID_INPUT")
            prev_open = bar.open_ms
            checked.append(bar)

        width = FRAMES_MS[frame]
        frame_end = (end_ms // width) * width
        visible = tuple(
            bar for bar in checked if bar.close_ms <= frame_end and bar.available_ms <= as_of_ms
        )
        suffix, has_gap = contiguous_suffix(visible, frame_end, width, RETAINED_COUNTS[frame])
        caller_issue = validated_issues.get(frame, "")
        window, err_status, err_reason = _require_window(
            frame, suffix, has_gap, caller_issue, ATR_MIN_BARS
        )
        if window is None:
            assert err_status is not None and err_reason is not None
            frames_out[frame] = {
                "status": err_status,
                "reason": err_reason,
                "frame": frame,
                "period": ATR_PERIOD,
                "unit": ATR_UNIT,
                "event_ms": frame_end,
                "available_ms": None,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "bar_count": len(suffix),
                "value": None,
            }  # type: ignore[typeddict-item]
            continue

        atr_val = atr14_series(suffix, period=ATR_PERIOD)[-1]
        if not atr_val.is_finite() or atr_val <= 0:
            frames_out[frame] = {
                "status": "INVALID_INPUT",
                "reason": f"INVALID_ATR:{frame}",
                "frame": frame,
                "period": ATR_PERIOD,
                "unit": ATR_UNIT,
                "event_ms": frame_end,
                "available_ms": None,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "bar_count": len(suffix),
                "value": None,
            }  # type: ignore[typeddict-item]
            continue

        avail_ms = max(bar.available_ms for bar in suffix)
        frames_out[frame] = {
            "status": "OK",
            "reason": "",
            "frame": frame,
            "period": ATR_PERIOD,
            "unit": ATR_UNIT,
            "event_ms": frame_end,
            "available_ms": avail_ms,
            "basis": "ESTIMATED_OHLCV_PROXY",
            "bar_count": len(suffix),
            "value": format_decimal(atr_val),
        }  # type: ignore[typeddict-item]

    return {
        "schema": ATR_EXTENSION_SCHEMA,
        "symbol": symbol,
        "namespace": namespace,
        "basis": basis,
        "as_of_ms": as_of_ms,
        "end_ms": end_ms,
        "source_sha": source_sha,
        "generation": generation,
        "frames": frames_out,
    }  # type: ignore[return-value]
