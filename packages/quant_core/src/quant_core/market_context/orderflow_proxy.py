"""Orderflow proxy, activity (HYP-R2-01), variance compression (HYP-R1-01 / QR1-F01),
OI lag masks (QR1-F03 / S7D-F02), and settled funding selection.

NOTE ON COMPRESSION PROXY DISTINCTION (QR1-F01 / S7D-F03):
``evaluate_compression`` implements the adapted S6 proxy ``flow_var_5m_pop48_z288_v1``:
  - 5m taker imbalance ``x = clamp(2*(B/V) - 1, -1, 1)`` (with ``V=0`` -> ``ZERO_VOLUME_WINDOW``)
  - 48-bar (4h) population variance ``v_i = sum((x - mean(x))^2) / 48``
  - Strictly prior 288-observation (24h) population mean/std baseline (``>= 336`` contiguous bars)
  - ``z = clamp((m - v_i) / s, -5, 5)`` (``s = 0`` -> ``DATA_UNAVAILABLE/FLAT_BASELINE``)
This adapted proxy is explicitly distinct from Stage 7's ``S7-ES-02``
(``flow_logvar_1h_samp144_pct30d_v1``) and is NOT a source-paper replication.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from .contracts import (
    COMPRESSION_PROXY_ID,
    COMPRESSION_STAGE7_DISTINCTION,
    DIGEST_RE,
    FRAMES_MS,
    FUNDING_MAX_AGE_MS,
    OI_LAGS_MS,
    OI_UNITS,
    OI_WINDOW_MS,
    ONE,
    SYMBOL_BASE_ASSET,
    ZERO,
    FundingPoint,
    OhlcvBar,
    OiMaskV1,
    OiPoint,
    exact,
    format_decimal,
)
from .primitives import bar_delta, validate_taker_volume_series
from .structure import raw_sfp

_FLOW_WICK_RATIO = Decimal("0.35")
_ABSORPTION_DELTA_MIN = Decimal("-0.05")
_ABSORPTION_RECOVERY_MIN = Decimal("0.08")
_COMPRESSION_VAR_WINDOW = 48
_COMPRESSION_BASELINE_WINDOW = 288
_COMPRESSION_MIN_BARS = _COMPRESSION_VAR_WINDOW + _COMPRESSION_BASELINE_WINDOW  # 336
_COMPRESSION_Z_BOUND = Decimal(5)

__all__ = [
    "COMPRESSION_PROXY_ID",
    "COMPRESSION_STAGE7_DISTINCTION",
    "evaluate_activity",
    "evaluate_compression",
    "evaluate_flow",
    "evaluate_funding",
    "evaluate_oi",
    "evaluate_oi_mask",
]


@exact
def evaluate_flow(
    h1_bars: Sequence[OhlcvBar],
    sub_5m_bars: Sequence[OhlcvBar],
    pool_map: dict[str, Any],
    tick: Decimal,
) -> tuple[str, str, dict[str, Any] | None]:
    """Evaluate Track C radar orderflow + raw SFP telemetry at hourly boundary H.

    Zero denominators in legacy ``_ratio`` are mapped to ``ZERO_VOLUME_WINDOW``
    before display per S6_FACTOR_CONTRACT.md.
    """
    issue = validate_taker_volume_series((*h1_bars, *sub_5m_bars))
    if issue == "TAKER_BUY_VOLUME_UNAVAILABLE":
        return "DATA_UNAVAILABLE", issue, None
    if issue == "TAKER_VOLUME_INVALID":
        return "INVALID_INPUT", issue, None

    trigger = h1_bars[-1]
    if trigger.volume <= ZERO:
        return "ZERO_VOLUME_WINDOW", "ZERO_VOLUME_WINDOW", None

    vol_24h = sum((bar.volume for bar in h1_bars[-24:]), ZERO)
    if vol_24h <= ZERO:
        return "ZERO_VOLUME_WINDOW", "ZERO_VOLUME_WINDOW", None

    cvd: list[Decimal] = []
    running = ZERO
    for bar in h1_bars:
        running = running + bar_delta(bar)
        cvd.append(running)

    raw_ratio = bar_delta(trigger) / trigger.volume
    cvd_24h_ratio = (cvd[-1] - cvd[-25]) / vol_24h

    sides: dict[str, dict[str, Any]] = {}
    sub_count = len(sub_5m_bars)
    for sign, direction in ((1, "LONG"), (-1, "SHORT")):
        start = min(
            range(sub_count),
            key=lambda idx: sub_5m_bars[idx].low if sign > 0 else -sub_5m_bars[idx].high,
        )
        recovery = sub_5m_bars[start:]
        rec_vol = sum((bar.volume for bar in recovery), ZERO)
        if rec_vol <= ZERO:
            return "ZERO_VOLUME_WINDOW", "ZERO_VOLUME_WINDOW", None
        rec_delta = sum((bar_delta(bar) for bar in recovery), ZERO)
        recovered = rec_delta / rec_vol
        directional_delta = sign * raw_ratio
        directional_recovery = sign * recovered
        sides[direction] = {
            "bar_delta_ratio_D": directional_delta,
            "absorption_ratio_D": directional_recovery,
            "absorption_ok": (
                directional_delta >= _ABSORPTION_DELTA_MIN
                and directional_recovery >= _ABSORPTION_RECOVERY_MIN
            ),
        }

    cvd_by_close = {bar.close_ms: val for bar, val in zip(h1_bars, cvd, strict=True)}
    candidate, sfp_reason = raw_sfp(pool_map, h1_bars, tick, _FLOW_WICK_RATIO)
    if candidate is None:
        direction_out: str | None = None
        absorption_out: str | None = None
        divergence_out: str | None = None
        status_out = sfp_reason or "NO_RAW_SFP"
    else:
        sign, pool = candidate
        direction_out = "LONG" if sign > 0 else "SHORT"
        absorption_out = format_decimal(sides[direction_out]["absorption_ratio_D"])
        if pool.latest_pivot_ms in cvd_by_close:
            div_val = sign * (cvd[-1] - cvd_by_close[pool.latest_pivot_ms])
            divergence_out = format_decimal(div_val)
        else:
            divergence_out = None
        status_out = "SFP_CONFIRMED"

    values: dict[str, Any] = {
        "cvd_24h_ratio": format_decimal(cvd_24h_ratio),
        "latest_1h_delta_ratio": format_decimal(raw_ratio),
        "latest_1h_sfp_side": direction_out,
        "latest_1h_sfp_status": status_out,
        "latest_1h_absorption_ratio": absorption_out,
        "latest_1h_cvd_divergence_D": divergence_out,
    }
    return "OK", "", values


@exact
def evaluate_activity(
    bars_12_5m: Sequence[OhlcvBar],
) -> tuple[str, str, dict[str, str] | None]:
    """Evaluate HYP-R2-01 hourly taker activity on exact 12 trailing 5m bars ending at H."""
    for bar in bars_12_5m:
        if bar.taker_buy_volume is not None and not (ZERO <= bar.taker_buy_volume <= bar.volume):
            return "INVALID_INPUT", "TAKER_VOLUME_INVALID", None
    for bar in bars_12_5m:
        if bar.taker_buy_volume is None:
            return "DATA_UNAVAILABLE", "TAKER_BUY_VOLUME_UNAVAILABLE", None

    total_vol = sum((bar.volume for bar in bars_12_5m), ZERO)
    if total_vol <= ZERO:
        return "ZERO_VOLUME_WINDOW", "ZERO_VOLUME_WINDOW", None

    signed_num = sum((bar_delta(bar) for bar in bars_12_5m), ZERO)
    signed = signed_num / total_vol
    absolute = abs(signed)
    return (
        "OK",
        "",
        {
            "signed": format_decimal(signed),
            "absolute": format_decimal(absolute),
        },
    )


@exact
def evaluate_compression(
    bars_336_5m: Sequence[OhlcvBar],
) -> tuple[str, str, dict[str, str] | None]:
    """Evaluate adapted S6 compression proxy ``flow_var_5m_pop48_z288_v1`` (QR1-F01).

    Requires exactly 336 contiguous 5m bars ending at E. Distinct from Stage 7
    ``S7-ES-02`` (``flow_logvar_1h_samp144_pct30d_v1``) and not a source-paper
    replication.
    """
    for bar in bars_336_5m:
        if bar.taker_buy_volume is not None and not (ZERO <= bar.taker_buy_volume <= bar.volume):
            return "INVALID_INPUT", "TAKER_VOLUME_INVALID", None
    for bar in bars_336_5m:
        if bar.taker_buy_volume is None:
            return "DATA_UNAVAILABLE", "TAKER_BUY_VOLUME_UNAVAILABLE", None
    for bar in bars_336_5m:
        if bar.volume <= ZERO:
            return "ZERO_VOLUME_WINDOW", "ZERO_VOLUME_WINDOW", None

    two = Decimal(2)
    neg_one = Decimal(-1)
    xs: list[Decimal] = []
    for bar in bars_336_5m:
        assert bar.taker_buy_volume is not None
        raw = two * (bar.taker_buy_volume / bar.volume) - ONE
        clamped = max(neg_one, min(ONE, raw))
        xs.append(clamped)

    win = Decimal(_COMPRESSION_VAR_WINDOW)
    variances: list[Decimal] = []
    for end_idx in range(_COMPRESSION_VAR_WINDOW - 1, _COMPRESSION_MIN_BARS):
        window_xs = xs[end_idx - _COMPRESSION_VAR_WINDOW + 1 : end_idx + 1]
        mu = sum(window_xs, ZERO) / win
        var_val = sum(((val - mu) * (val - mu) for val in window_xs), ZERO) / win
        variances.append(var_val)

    # Strictly prior 288-observation baseline: v_{i-288} .. v_{i-1} (excludes current v_i).
    baseline = variances[:_COMPRESSION_BASELINE_WINDOW]
    current_v = variances[-1]
    base_n = Decimal(_COMPRESSION_BASELINE_WINDOW)
    mean_v = sum(baseline, ZERO) / base_n
    var_base = sum(((val - mean_v) * (val - mean_v) for val in baseline), ZERO) / base_n
    std_v = var_base.sqrt()

    if std_v == ZERO:
        return "DATA_UNAVAILABLE", "FLAT_BASELINE", None

    z_raw = (mean_v - current_v) / std_v
    z = max(-_COMPRESSION_Z_BOUND, min(_COMPRESSION_Z_BOUND, z_raw))
    return (
        "OK",
        "",
        {
            "variance": format_decimal(current_v),
            "z": format_decimal(z),
        },
    )


def _oi_mask_dict(
    *,
    lag_ms: int,
    status: str,
    start_ms: int,
    end_ms: int,
    receipt_ms: int | None = None,
    available_ms: int | None = None,
    age_ms: int | None = None,
    base_asset: str | None = None,
    delta_base: str | None = None,
) -> OiMaskV1:
    return {
        "lag_ms": lag_ms,
        "status": status,  # type: ignore[typeddict-item]
        "start_ms": start_ms,
        "end_ms": end_ms,
        "receipt_ms": receipt_ms,
        "available_ms": available_ms,
        "age_ms": age_ms,
        "base_asset": base_asset,  # type: ignore[typeddict-item]
        "delta_base": delta_base,
    }


def _oi_point_invalid(point: OiPoint, *, namespace: str) -> bool:
    """Return True if an OiPoint in-window has invalid domain values or missing live receipt."""
    if point.event_ms % FRAMES_MS["5m"] != 0:
        return True
    if point.quantity is None or not point.quantity.is_finite() or point.quantity < ZERO:
        return True
    if point.notional is not None and (not point.notional.is_finite() or point.notional < ZERO):
        return True
    if point.unit not in OI_UNITS:
        return True
    if point.base_per_contract is not None and (
        not point.base_per_contract.is_finite() or point.base_per_contract <= ZERO
    ):
        return True
    return namespace == "LIVE_PUBLIC" and point.receipt_ms is None


@exact
def evaluate_oi_mask(
    *,
    symbol: str,
    namespace: str,
    lag_ms: int,
    hour_ms: int,
    as_of_ms: int,
    observed_oi: Sequence[OiPoint],
    m5_by_open: Mapping[int, OhlcvBar],
) -> OiMaskV1:
    """Evaluate one OI lag mask (+5m or +15m) with locked precedence order.

    Precedence per S6_FACTOR_CONTRACT.md:
      1. INVALID_INPUT
      2. GAP (duplicate/order or interior gap)
      3. MISSING (missing exact endpoint)
      4. NOT_VISIBLE (already observed point fails effective visibility <= T)
      5. STALE (age_ms > lag_ms + 300_000)
      6. UNIT_UNKNOWN (missing/mismatched/expired/unverified unit certificate)
      7. VOLUME_VIOLATION (per-5m-interval or full-hour abs delta > base volume)
    """
    step = FRAMES_MS["5m"]
    e_raw = ((hour_ms - lag_ms) // step) * step
    start_raw = e_raw - OI_WINDOW_MS

    if start_raw < 0 or e_raw < OI_WINDOW_MS:
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="MISSING",
            start_ms=max(0, start_raw),
            end_ms=max(0, e_raw),
        )

    start_ms = start_raw
    end_ms = e_raw
    window_pts = [pt for pt in observed_oi if start_ms <= pt.event_ms <= end_ms]

    # 1. Invalid input check on all in-window observed points before arithmetic.
    for pt in window_pts:
        if _oi_point_invalid(pt, namespace=namespace):
            return _oi_mask_dict(
                lag_ms=lag_ms,
                status="INVALID_INPUT",
                start_ms=start_ms,
                end_ms=end_ms,
            )

    # 2. Duplicate/reordering or interior gap check.
    has_end_observed = any(pt.event_ms == end_ms for pt in window_pts)
    observed_age = as_of_ms - end_ms if has_end_observed else None
    for idx in range(1, len(window_pts)):
        prev_ms = window_pts[idx - 1].event_ms
        curr_ms = window_pts[idx].event_ms
        if curr_ms <= prev_ms or (curr_ms - prev_ms) > step:
            return _oi_mask_dict(
                lag_ms=lag_ms,
                status="GAP",
                start_ms=start_ms,
                end_ms=end_ms,
                age_ms=observed_age,
            )

    # 3. Missing endpoint check (require exact 13 adjacent 5m points from start_ms to end_ms).
    if (
        not window_pts
        or window_pts[0].event_ms != start_ms
        or window_pts[-1].event_ms != end_ms
        or len(window_pts) != 13
    ):
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="MISSING",
            start_ms=start_ms,
            end_ms=end_ms,
            age_ms=observed_age,
        )

    # 4. Effective visibility check (keep future availability/receipt hidden on NOT_VISIBLE).
    point_visibilities: list[int] = []
    for pt in window_pts:
        eff = max(pt.available_ms, pt.event_ms + lag_ms)
        if pt.receipt_ms is not None:
            eff = max(eff, pt.receipt_ms)
        if eff > as_of_ms:
            return _oi_mask_dict(
                lag_ms=lag_ms,
                status="NOT_VISIBLE",
                start_ms=start_ms,
                end_ms=end_ms,
                receipt_ms=None,
                available_ms=None,
                age_ms=as_of_ms - end_ms,
            )
        point_visibilities.append(eff)

    all_receipts = [pt.receipt_ms for pt in window_pts]
    oi_receipt_ms = max(r for r in all_receipts if r is not None) if all(
        r is not None for r in all_receipts
    ) else None
    oi_max_vis = max(point_visibilities)
    age_ms = as_of_ms - end_ms

    # Collect matched 12 5m candles covering [start_ms, end_ms).
    matched_bars = [m5_by_open.get(start_ms + idx * step) for idx in range(12)]
    all_bars_present = all(bar is not None for bar in matched_bars)
    bar_max_avail = max(bar.available_ms for bar in matched_bars if bar is not None) if all_bars_present else None

    # 5. Stale check: age_ms > L + 300_000 -> STALE.
    if age_ms > lag_ms + step:
        avail_stamp = max(oi_max_vis, bar_max_avail) if bar_max_avail is not None else None
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="STALE",
            start_ms=start_ms,
            end_ms=end_ms,
            receipt_ms=oi_receipt_ms,
            available_ms=avail_stamp,
            age_ms=age_ms,
        )

    # 6. Unit certificate verification (positive unit evidence valid at T mandatory even for BASE).
    expected_base = SYMBOL_BASE_ASSET[symbol]
    first_unit = window_pts[0].unit
    first_mult = window_pts[0].base_per_contract
    unit_ok = first_unit in ("BASE", "CONTRACT")
    if unit_ok:
        for pt in window_pts:
            if pt.unit != first_unit:
                unit_ok = False
                break
            if pt.base_asset != expected_base:
                unit_ok = False
                break
            if pt.unit_evidence_sha is None or not DIGEST_RE.fullmatch(pt.unit_evidence_sha):
                unit_ok = False
                break
            if pt.unit_available_ms is None or pt.unit_available_ms > as_of_ms:
                unit_ok = False
                break
            if first_unit == "CONTRACT":
                if pt.base_per_contract is None or pt.base_per_contract != first_mult:
                    unit_ok = False
                    break
            else:
                if pt.base_per_contract is not None and pt.base_per_contract != ONE:
                    unit_ok = False
                    break

    if not unit_ok:
        avail_stamp = max(oi_max_vis, bar_max_avail) if bar_max_avail is not None else None
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="UNIT_UNKNOWN",
            start_ms=start_ms,
            end_ms=end_ms,
            receipt_ms=oi_receipt_ms,
            available_ms=avail_stamp,
            age_ms=age_ms,
        )

    unit_max_vis = max(pt.unit_available_ms for pt in window_pts if pt.unit_available_ms is not None)
    oi_eff_vis = max(oi_max_vis, unit_max_vis)

    # Matched 5m candles are required to verify volume bounds.
    if not all_bars_present:
        any_bar = any(bar is not None for bar in matched_bars)
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="GAP" if any_bar else "MISSING",
            start_ms=start_ms,
            end_ms=end_ms,
            receipt_ms=oi_receipt_ms,
            available_ms=None,
            age_ms=age_ms,
            base_asset=expected_base,
        )

    assert bar_max_avail is not None
    mask_avail = max(oi_eff_vis, bar_max_avail)

    # 7. Exact base-quantity conversion and 12-subinterval + full-hour volume checks.
    q_base: list[Decimal] = []
    for pt in window_pts:
        assert pt.quantity is not None
        if first_unit == "BASE":
            q_base.append(pt.quantity)
        else:
            assert pt.base_per_contract is not None
            q_base.append(pt.quantity * pt.base_per_contract)

    bars_12 = [bar for bar in matched_bars if bar is not None]
    for idx in range(1, 13):
        sub_delta = abs(q_base[idx] - q_base[idx - 1])
        if sub_delta > bars_12[idx - 1].volume:
            return _oi_mask_dict(
                lag_ms=lag_ms,
                status="VOLUME_VIOLATION",
                start_ms=start_ms,
                end_ms=end_ms,
                receipt_ms=oi_receipt_ms,
                available_ms=mask_avail,
                age_ms=age_ms,
                base_asset=expected_base,
            )

    delta_base = q_base[12] - q_base[0]
    total_vol = sum((bar.volume for bar in bars_12), ZERO)
    if abs(delta_base) > total_vol:
        return _oi_mask_dict(
            lag_ms=lag_ms,
            status="VOLUME_VIOLATION",
            start_ms=start_ms,
            end_ms=end_ms,
            receipt_ms=oi_receipt_ms,
            available_ms=mask_avail,
            age_ms=age_ms,
            base_asset=expected_base,
        )

    return _oi_mask_dict(
        lag_ms=lag_ms,
        status="OK",
        start_ms=start_ms,
        end_ms=end_ms,
        receipt_ms=oi_receipt_ms,
        available_ms=mask_avail,
        age_ms=age_ms,
        base_asset=expected_base,
        delta_base=format_decimal(delta_base),
    )


@exact
def evaluate_oi(
    *,
    symbol: str,
    namespace: str,
    hour_ms: int,
    as_of_ms: int,
    oi_points: Sequence[OiPoint],
    m5_bars: Sequence[OhlcvBar],
) -> tuple[str, str, int | None, dict[str, OiMaskV1]]:
    """Evaluate both OI lag masks (+5m primary, +15m sensitivity) independently."""
    observed_oi = [pt for pt in oi_points if pt.available_ms <= as_of_ms and pt.event_ms <= hour_ms]
    m5_by_open = {bar.open_ms: bar for bar in m5_bars if bar.available_ms <= as_of_ms}

    lag5 = evaluate_oi_mask(
        symbol=symbol,
        namespace=namespace,
        lag_ms=OI_LAGS_MS[0],
        hour_ms=hour_ms,
        as_of_ms=as_of_ms,
        observed_oi=observed_oi,
        m5_by_open=m5_by_open,
    )
    lag15 = evaluate_oi_mask(
        symbol=symbol,
        namespace=namespace,
        lag_ms=OI_LAGS_MS[1],
        hour_ms=hour_ms,
        as_of_ms=as_of_ms,
        observed_oi=observed_oi,
        m5_by_open=m5_by_open,
    )

    valid_stamps = [
        mask["available_ms"]
        for mask in (lag5, lag15)
        if mask["status"] == "OK" and mask["available_ms"] is not None
    ]
    values = {"lag5": lag5, "lag15": lag15}
    if valid_stamps:
        return "OK", "", max(valid_stamps), values
    # Neither mask valid: retain diagnostic masks in values; reason = primary mask status.
    return "DATA_UNAVAILABLE", lag5["status"], None, values


@exact
def evaluate_funding(
    *,
    namespace: str,
    end_ms: int,
    as_of_ms: int,
    funding_points: Sequence[FundingPoint],
) -> tuple[str, str, int, int | None, dict[str, Any] | None]:
    """Select latest settled funding by E with effective availability <= T and age <= 90_000_000ms.

    Returns ``(status, reason, event_ms, available_ms, values)``.
    """
    observed = [pt for pt in funding_points if pt.event_ms <= end_ms and pt.available_ms <= as_of_ms]
    if namespace == "LIVE_PUBLIC" and any(pt.receipt_ms is None for pt in observed):
        return "INVALID_INPUT", "RECEIPT_REQUIRED", end_ms, None, None

    eligible: list[tuple[FundingPoint, int]] = []
    for pt in observed:
        eff_avail = max(pt.available_ms, pt.receipt_ms) if pt.receipt_ms is not None else pt.available_ms
        if eff_avail <= as_of_ms:
            eligible.append((pt, eff_avail))

    # Reject duplicate or conflicting settled rates at the same event timestamp.
    seen_events: set[int] = set()
    for pt, _ in eligible:
        if pt.event_ms in seen_events:
            return "INVALID_INPUT", "AMBIGUOUS_FUNDING", end_ms, None, None
        seen_events.add(pt.event_ms)

    if not eligible:
        return "DATA_UNAVAILABLE", "FUNDING_MISSING", end_ms, None, None

    latest_pt, latest_avail = max(eligible, key=lambda item: item[0].event_ms)
    age_ms = as_of_ms - latest_pt.event_ms
    if age_ms > FUNDING_MAX_AGE_MS:
        return "STALE", "FUNDING_STALE", end_ms, None, None

    return (
        "OK",
        "",
        latest_pt.event_ms,
        latest_avail,
        {
            "rate": format_decimal(latest_pt.rate),
            "age_ms": age_ms,
        },
    )
