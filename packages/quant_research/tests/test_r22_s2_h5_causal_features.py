"""Synthetic parity, causality, hygiene, and H12-v1 row-join tests for R22 S2-H5-A.

Strictly offline synthetic fixtures only: zero empirical DEV runs, zero real data reads,
zero Holdout access, zero imports of unmerged H12 or S2-G branch modules.
"""

from __future__ import annotations

import copy
import itertools
import math
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from quant_research._common import ZERO, ResearchError
from quant_research.r22.market import MarketProvenance, MarketQuality, MarketRecord
from quant_research.r22.s2_h5_contracts import (
    DEV_CUTOFF_MS,
    G_SOURCE_PIN_COMMIT,
    H5_CONTRACT_VERSION,
    H5_FEATURE_NAMES,
    H5_GT_FEATURE_NAMES,
    H5_GV_FEATURE_NAMES,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_15M,
    H5FeatureConfig,
    H5FeatureDiagnostics,
    H5FeatureOutput,
    ObservedBar,
    build_feature_manifest,
    manifest_as_dict,
    normalize_timestamp_ms,
    resolve_effective_cutoff_ms,
    validate_h5_output_bounds,
    validate_h12_row,
)
from quant_research.r22.s2_h5_features import (
    adapt_h12_rows_with_h5,
    compute_h5_features,
    compute_h5_features_for_row,
    join_h5_features_to_row,
)
from quant_research.r22.s2_h5_handoff import (
    SHARED_INVENTED_H12_ROW,
    SHARED_INVENTED_PARTIAL_FILL_OUTCOME,
    SHARED_INVENTED_UNFILLED_OUTCOME,
    SYNTH_FULL_WARMUP_T0_MS,
    build_full_warmup_eth_fixture,
    build_h5a_verification_bundle,
    build_h5b_ablation_spec,
    build_shared_row_lookback_bars,
    make_shared_invented_row,
)
from quant_research.records import LookaheadError

# ---------------------------------------------------------------------------
# Independent reference implementation of pinned S2-G (94cf0960a3398071...)
# formulas for direct mathematical parity assertions.
# ---------------------------------------------------------------------------


def _ref_ema(values: list[Decimal], period: int) -> list[Decimal]:
    seed = sum(values[:period], ZERO) / Decimal(period)
    out = [seed]
    alpha = Decimal("2") / Decimal(period + 1)
    for v in values[period:]:
        out.append(out[-1] + alpha * (v - out[-1]))
    return out


def _ref_wilder_atr(bars: list[dict[str, Decimal]], period: int) -> Decimal:
    trs = [
        max(
            curr["high"] - curr["low"],
            abs(curr["high"] - prev["close"]),
            abs(curr["low"] - prev["close"]),
        )
        for prev, curr in itertools.pairwise(bars)
    ]
    val = sum(trs[:period], ZERO) / Decimal(period)
    for tr in trs[period:]:
        val = (Decimal(period - 1) * val + tr) / Decimal(period)
    return val


def _ref_kaufman_er(closes: list[Decimal], period: int) -> Decimal:
    seg = closes[-(period + 1) :]
    net = abs(seg[-1] - seg[0])
    path = sum((abs(b - a) for a, b in itertools.pairwise(seg)), ZERO)
    return ZERO if path <= ZERO else net / path


def _ref_median(values: list[Decimal]) -> Decimal:
    s = sorted(values)
    m = len(s) // 2
    return s[m] if len(s) % 2 == 1 else (s[m - 1] + s[m]) / Decimal("2")


def _ref_rv(closes: list[Decimal], period: int) -> float:
    seg = closes[-(period + 1) :]
    rets = [math.log(float(b) / float(a)) for a, b in itertools.pairwise(seg)]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(max(var, 0.0))


def _ref_bb_width(closes: list[Decimal], period: int) -> list[float]:
    fc = [float(c) for c in closes]
    out: list[float] = []
    for idx in range(period - 1, len(fc)):
        win = fc[idx - period + 1 : idx + 1]
        mean = sum(win) / period
        var = sum((x - mean) ** 2 for x in win) / period
        out.append(4.0 * math.sqrt(max(var, 0.0)) / mean if mean > 0 else 0.0)
    return out


def _ref_resample(bars: list[ObservedBar], decision_ms: int, frame_ms: int) -> list[dict[str, Any]]:
    perp = {
        b.open_ms: b
        for b in bars
        if b.source == "perp" and b.close_ms <= decision_ms and b.available_ms <= decision_ms
    }
    spot = {
        b.open_ms: b
        for b in bars
        if b.source == "spot" and b.close_ms <= decision_ms and b.available_ms <= decision_ms
    }
    needed = frame_ms // MS_5M
    out: list[dict[str, Any]] = []
    bucket: list[ObservedBar] = []
    for open_ms in sorted(perp):
        b = perp[open_ms]
        b_open = (b.open_ms // frame_ms) * frame_ms
        if bucket and (bucket[0].open_ms // frame_ms) * frame_ms != b_open:
            bucket.clear()
        if not bucket and b.open_ms != b_open:
            continue
        bucket.append(b)
        if len(bucket) == needed and b.close_ms == b_open + frame_ms:
            sp_list = [spot.get(x.open_ms) for x in bucket]
            sp_ok = all(x is not None for x in sp_list)
            out.append(
                {
                    "open": bucket[0].open,
                    "high": max(x.high for x in bucket),
                    "low": min(x.low for x in bucket),
                    "close": bucket[-1].close,
                    "quote_volume": sum((x.quote_volume for x in bucket), ZERO),
                    "trade_count": sum(x.trade_count for x in bucket),
                    "spot_open": sp_list[0].open if sp_ok else None,
                    "spot_close": sp_list[-1].close if sp_ok else None,
                }
            )
            bucket.clear()
    return out


# ---------------------------------------------------------------------------
# 1. Shared invented row, missing source, and outcome/holding independence
# ---------------------------------------------------------------------------


def test_shared_invented_row_valid_output_and_completed_bar_only() -> None:
    row = make_shared_invented_row()
    row_snapshot = copy.deepcopy(row)
    bars = build_shared_row_lookback_bars(include_spot=True, include_delayed_future_bars=True)

    h5 = compute_h5_features_for_row(row, bars)
    joined = join_h5_features_to_row(row, h5)

    # Original row strictly unmutated.
    assert row == row_snapshot
    assert joined is not row
    assert joined["features"] is not row["features"]
    assert joined["missing_flags"] is not row["missing_flags"]

    # Completed canonical 15m bar [0, 900_000]: perp open=2000 close=2012, spot open=2000 close=2010.
    # Forming 15m bar [900_000, 1_200_000] and future bars MUST NOT leak.
    expected_basis_bps = float(
        Decimal("10000") * (Decimal("2012") - Decimal("2010")) / Decimal("2010")
    )
    expected_ret_diff_bps = float(
        Decimal("10000") * (Decimal("12") / Decimal("2000") - Decimal("10") / Decimal("2000"))
    )
    assert h5.features["g_t_basis_15m_bps"] == pytest.approx(
        expected_basis_bps, rel=1e-12, abs=1e-12
    )
    assert h5.missing_flags["g_t_basis_15m_bps"] is False
    assert h5.features["g_v_perp_spot_ret_diff_15m_bps"] == pytest.approx(
        expected_ret_diff_bps, rel=1e-12, abs=1e-12
    )
    assert h5.missing_flags["g_v_perp_spot_ret_diff_15m_bps"] is False

    # Longer trailing windows are explicitly in warmup -> None + missing=True.
    for name in H5_FEATURE_NAMES:
        if name not in ("g_t_basis_15m_bps", "g_v_perp_spot_ret_diff_15m_bps"):
            assert h5.features[name] is None
            assert h5.missing_flags[name] is True

    # Max included H5 availability is 900_000 (completed 15m bar), joined row keeps max(1_300_000, 900_000).
    assert h5.feature_available_ms == 900_000
    assert joined["feature_available_ms"] == 1_300_000
    assert joined["feature_available_ms"] <= joined["decision_ms"]
    assert joined["features"]["spot_acceptance"] == 0.5
    assert joined["features"]["perp_recovery"] == 1.0
    assert joined["features"]["volatility"] == 0.02
    assert joined["missing_flags"]["spot_acceptance"] is False


def test_shared_invented_row_missing_source_explicit_flags() -> None:
    row = make_shared_invented_row()
    h5_empty = compute_h5_features_for_row(row, [])
    joined = join_h5_features_to_row(row, h5_empty)

    assert h5_empty.feature_available_ms is None
    assert all(h5_empty.features[name] is None for name in H5_FEATURE_NAMES)
    assert all(h5_empty.missing_flags[name] is True for name in H5_FEATURE_NAMES)
    assert joined["feature_available_ms"] == 1_300_000
    assert set(joined["features"]) == set(row["features"]) | set(H5_FEATURE_NAMES)

    # Other-asset-only stream also yields explicit missing flags for ETHUSDT.
    btc_bar = ObservedBar(
        instrument="BTCUSDT",
        source="perp",
        open_ms=0,
        close_ms=300_000,
        available_ms=300_000,
        open=Decimal("60000"),
        high=Decimal("60100"),
        low=Decimal("59900"),
        close=Decimal("60050"),
    )
    h5_other = compute_h5_features_for_row(row, [btc_bar])
    assert h5_other.feature_available_ms is None
    assert h5_other.diagnostics.bars_excluded_other_asset == 1
    assert all(h5_other.missing_flags[name] is True for name in H5_FEATURE_NAMES)


def test_zero_dependency_on_future_outcomes_partial_fills_or_holdings() -> None:
    bars = build_shared_row_lookback_bars(include_spot=True, include_delayed_future_bars=True)
    row_base = make_shared_invented_row()
    row_partial_fill = make_shared_invented_row(
        extra_fields={
            "outcome_record": dict(SHARED_INVENTED_PARTIAL_FILL_OUTCOME),
            "account_holding_qty": "0.75",
            "feasible_plans": ["FLAT", "IMMEDIATE_12H", "IMMEDIATE_24H"],
        }
    )
    row_unfilled = make_shared_invented_row(
        extra_fields={
            "outcome_record": dict(SHARED_INVENTED_UNFILLED_OUTCOME),
            "account_holding_qty": "0",
            "feasible_plans": ["FLAT"],
        }
    )

    h5_base = compute_h5_features_for_row(row_base, bars)
    h5_partial = compute_h5_features_for_row(row_partial_fill, bars)
    h5_unfilled = compute_h5_features_for_row(row_unfilled, bars)

    assert dict(h5_base.features) == dict(h5_partial.features) == dict(h5_unfilled.features)
    assert (
        dict(h5_base.missing_flags)
        == dict(h5_partial.missing_flags)
        == dict(h5_unfilled.missing_flags)
    )
    assert (
        h5_base.feature_available_ms
        == h5_partial.feature_available_ms
        == h5_unfilled.feature_available_ms
    )

    # Joined row preserves outcome_record and feasible_plans without mutating original.
    joined_partial = join_h5_features_to_row(row_partial_fill, h5_partial)
    assert joined_partial["outcome_record"] == dict(SHARED_INVENTED_PARTIAL_FILL_OUTCOME)
    assert joined_partial["outcome_record"] is not row_partial_fill["outcome_record"]
    assert joined_partial["feasible_plans"] == ["FLAT", "IMMEDIATE_12H", "IMMEDIATE_24H"]


# ---------------------------------------------------------------------------
# 2. Exact mathematical parity with pinned S2-G primitives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["TREND_PAUSE", "COMPRESSION_SQUEEZE"])
def test_exact_causal_feature_parity_with_pinned_g_primitives(mode: str) -> None:
    cfg = H5FeatureConfig()
    bars, decision_ms = build_full_warmup_eth_fixture(
        num_4h_bars=25, mode=mode, include_spot=True, extra_future_5m_bars=4
    )
    h5 = compute_h5_features("ETHUSDT", decision_ms, bars, config=cfg)

    # All 17 features warmed up and finite.
    assert all(h5.missing_flags[name] is False for name in H5_FEATURE_NAMES)
    assert all(
        h5.features[name] is not None and math.isfinite(h5.features[name])
        for name in H5_FEATURE_NAMES
    )
    assert h5.feature_available_ms == decision_ms

    m15 = _ref_resample(bars, decision_ms, MS_15M)
    h1 = _ref_resample(bars, decision_ms, MS_1H)
    h4 = _ref_resample(bars, decision_ms, MS_4H)

    closes_4h = [b["close"] for b in h4]
    atr_4h = _ref_wilder_atr(h4, cfg.atr_4h_period)
    ema_4h = _ref_ema(closes_4h, cfg.ema_4h_period)
    tr_4h = max(
        h4[-1]["high"] - h4[-1]["low"],
        abs(h4[-1]["high"] - h4[-2]["close"]),
        abs(h4[-1]["low"] - h4[-2]["close"]),
    )

    closes_1h = [b["close"] for b in h1]
    atr_1h = _ref_wilder_atr(h1, cfg.atr_1h_period)
    ema_1h = _ref_ema(closes_1h, cfg.ema_1h_period)
    rv_ratio = _ref_rv(closes_1h, cfg.rv_short_1h_period) / _ref_rv(
        closes_1h, cfg.rv_long_1h_period
    )
    bb_series = _ref_bb_width(closes_1h, cfg.bb_1h_period)
    bb_tail = bb_series[-cfg.bb_rank_1h_window :]
    bb_rank = sum(1 for x in bb_tail if x <= bb_tail[-1]) / len(bb_tail)

    min_1h_comp = max(
        cfg.ema_1h_period,
        cfg.atr_1h_period + 1,
        cfg.rv_long_1h_period + 1,
        cfg.bb_1h_period + cfg.bb_rank_1h_window - 1,
    )
    ref_streak = 0
    for idx in range(min_1h_comp - 1, len(h1)):
        pref_h1 = h1[: idx + 1]
        pref_c = closes_1h[: idx + 1]
        a1 = _ref_wilder_atr(pref_h1, cfg.atr_1h_period)
        e1 = _ref_ema(pref_c, cfg.ema_1h_period)[-1]
        r_s = _ref_rv(pref_c, cfg.rv_short_1h_period)
        r_l = _ref_rv(pref_c, cfg.rv_long_1h_period)
        rr = (r_s / r_l) if r_l > 0 else 999.0
        bbs = _ref_bb_width(pref_c, cfg.bb_1h_period)
        bt = bbs[-cfg.bb_rank_1h_window :]
        bbr = sum(1 for x in bt if x <= bt[-1]) / len(bt)
        near = abs(pref_c[-1] - e1) <= cfg.coil_ema_max_atr_1h * a1
        if (rr <= cfg.comp_rv_ratio_max or bbr <= cfg.comp_bb_rank_max) and near:
            ref_streak += 1
        else:
            ref_streak = 0

    atr_15m = _ref_wilder_atr(m15, cfg.atr_15m_period)
    pause_slice = m15[-cfg.pause_15m_bars :]
    impulse_slice = m15[-(cfg.impulse_15m_bars + cfg.pause_15m_bars) : -cfg.pause_15m_bars]
    mean_pause_range = sum((b["high"] - b["low"] for b in pause_slice), ZERO) / Decimal(
        len(pause_slice)
    )
    med_qvol = _ref_median([b["quote_volume"] for b in m15[-cfg.qvol_15m_median_period :]])
    mean_pause_qvol = sum((b["quote_volume"] for b in pause_slice), ZERO) / Decimal(
        len(pause_slice)
    )
    curr_basis = (
        Decimal("10000") * (m15[-1]["close"] - m15[-1]["spot_close"]) / m15[-1]["spot_close"]
    )
    imp_basis = sum(
        (
            Decimal("10000") * (b["close"] - b["spot_close"]) / b["spot_close"]
            for b in impulse_slice
        ),
        ZERO,
    ) / Decimal(len(impulse_slice))
    box_slice = m15[-cfg.box_15m_bars :]
    box_width = max(b["high"] for b in box_slice) - min(b["low"] for b in box_slice)
    tickets = [
        b["quote_volume"] / Decimal(b["trade_count"]) for b in m15[-cfg.ticket_15m_median_period :]
    ]
    ticket_rel = tickets[-1] / _ref_median(tickets)
    perp_ret = (m15[-1]["close"] - m15[-1]["open"]) / m15[-1]["open"]
    spot_ret = (m15[-1]["spot_close"] - m15[-1]["spot_open"]) / m15[-1]["spot_open"]

    expected = {
        "g_t_er_4h": float(_ref_kaufman_er(closes_4h, cfg.er_4h_period)),
        "g_t_ema_slope_4h_atr": float(
            (ema_4h[-1] - ema_4h[-(1 + cfg.ema_4h_slope_lookback)]) / atr_4h
        ),
        "g_t_ema_stretch_4h_atr": float((closes_4h[-1] - ema_4h[-1]) / atr_4h),
        "g_t_ema_slope_1h_atr": float(
            (ema_1h[-1] - ema_1h[-(1 + cfg.ema_1h_slope_lookback)]) / atr_1h
        ),
        "g_t_shock_tr_ratio_4h": float(tr_4h / atr_4h),
        "g_t_pause_range_rel_15m": float(mean_pause_range / atr_15m),
        "g_t_pause_qvol_rel_15m": float(mean_pause_qvol / med_qvol),
        "g_t_basis_15m_bps": float(curr_basis),
        "g_t_basis_delta_15m_bps": float(curr_basis - imp_basis),
        "g_v_rv_ratio_1h": rv_ratio,
        "g_v_bb_width_rank_1h": bb_rank,
        "g_v_coil_ema_dist_1h_atr": float(abs(closes_1h[-1] - ema_1h[-1]) / atr_1h),
        "g_v_comp_streak_1h": float(ref_streak),
        "g_v_box_width_15m_atr_1h": float(box_width / atr_1h),
        "g_v_expand_range_15m_atr": float((m15[-1]["high"] - m15[-1]["low"]) / atr_15m),
        "g_v_ticket_rel_15m": float(ticket_rel),
        "g_v_perp_spot_ret_diff_15m_bps": float(Decimal("10000") * (perp_ret - spot_ret)),
    }
    for name, exp_val in expected.items():
        assert h5.features[name] == pytest.approx(exp_val, rel=1e-12, abs=1e-12), (
            f"Mismatch for {name}"
        )

    if mode == "COMPRESSION_SQUEEZE":
        assert (
            h5.features["g_v_comp_streak_1h"] is not None
            and h5.features["g_v_comp_streak_1h"] >= 3.0
        )
    else:
        assert h5.features["g_t_er_4h"] is not None and h5.features["g_t_er_4h"] > 0.3
        assert (
            h5.features["g_t_pause_range_rel_15m"] is not None
            and h5.features["g_t_pause_range_rel_15m"] < 0.85
        )


def test_features_compute_even_when_g_thresholds_fail() -> None:
    # Construct a 4h shock bar (TR >> 3.0 * ATR_4h) that G-T and G-V state machines reject.
    bars, decision_ms = build_full_warmup_eth_fixture(num_4h_bars=25, mode="TREND_PAUSE")
    shocked = []
    for b in bars:
        if b.source == "perp" and b.close_ms == decision_ms:
            shocked.append(
                ObservedBar(
                    instrument=b.instrument,
                    source=b.source,
                    open_ms=b.open_ms,
                    close_ms=b.close_ms,
                    available_ms=b.available_ms,
                    open=b.open,
                    high=b.high + Decimal("600.00"),
                    low=b.low,
                    close=b.close,
                    volume=b.volume,
                    quote_volume=b.quote_volume,
                    trade_count=b.trade_count,
                )
            )
        else:
            shocked.append(b)
    h5 = compute_h5_features("ETHUSDT", decision_ms, shocked)
    assert h5.features["g_t_shock_tr_ratio_4h"] is not None
    assert h5.features["g_t_shock_tr_ratio_4h"] > 3.0
    assert all(h5.missing_flags[name] is False for name in H5_FEATURE_NAMES)


# ---------------------------------------------------------------------------
# 3. Prefix invariance, availability cutoff, delayed events, completed bars
# ---------------------------------------------------------------------------


def test_prefix_invariance_under_future_perturbations() -> None:
    prefix_bars, decision_ms = build_full_warmup_eth_fixture(
        num_4h_bars=25, mode="TREND_PAUSE", extra_future_5m_bars=0
    )
    extended_bars, _ = build_full_warmup_eth_fixture(
        num_4h_bars=25, mode="TREND_PAUSE", extra_future_5m_bars=18
    )
    # Also inject NaN, Inf, and conflicting duplicate bars strictly in the future.
    corrupt_future = list(extended_bars) + [
        ObservedBar(
            instrument="ETHUSDT",
            source="perp",
            open_ms=decision_ms,
            close_ms=decision_ms + MS_5M,
            available_ms=decision_ms + MS_5M,
            open=float("nan"),
            high=float("inf"),
            low=-10.0,
            close=float("nan"),
        ),
        ObservedBar(
            instrument="ETHUSDT",
            source="perp",
            open_ms=decision_ms,
            close_ms=decision_ms + MS_5M,
            available_ms=decision_ms + MS_5M,
            open=Decimal("99999"),
            high=Decimal("100000"),
            low=Decimal("1"),
            close=Decimal("50000"),
        ),
    ]

    out_prefix = compute_h5_features("ETHUSDT", decision_ms, prefix_bars)
    out_extended = compute_h5_features("ETHUSDT", decision_ms, extended_bars)
    out_corrupt_future = compute_h5_features("ETHUSDT", decision_ms, corrupt_future)

    assert (
        dict(out_prefix.features)
        == dict(out_extended.features)
        == dict(out_corrupt_future.features)
    )
    assert (
        dict(out_prefix.missing_flags)
        == dict(out_extended.missing_flags)
        == dict(out_corrupt_future.missing_flags)
    )
    assert (
        out_prefix.feature_available_ms
        == out_extended.feature_available_ms
        == out_corrupt_future.feature_available_ms
        == decision_ms
    )
    assert out_corrupt_future.diagnostics.bars_excluded_future_close > 0


def test_availability_cutoff_delayed_events_and_no_extra_bar_lag() -> None:
    bars, decision_ms = build_full_warmup_eth_fixture(num_4h_bars=25, mode="TREND_PAUSE")

    # (a) Exact boundary availability: bar closing at decision_ms with available_ms == decision_ms IS included immediately.
    at_boundary = compute_h5_features("ETHUSDT", decision_ms, bars)
    assert at_boundary.feature_available_ms == decision_ms
    assert at_boundary.diagnostics.completed_4h_contiguous == 25

    # (b) One 5m bar earlier (forming 15m/1h/4h bucket): latest completed 4h bar is #24, NOT #25.
    one_bar_earlier = compute_h5_features("ETHUSDT", decision_ms - MS_5M, bars)
    assert one_bar_earlier.diagnostics.completed_4h_contiguous == 24
    assert one_bar_earlier.feature_available_ms == decision_ms - MS_15M
    assert (
        one_bar_earlier.features["g_t_basis_15m_bps"] != at_boundary.features["g_t_basis_15m_bps"]
    )

    # (c) Delayed latest bar (close_ms == decision_ms, available_ms == decision_ms + 1): strictly excluded.
    delayed_latest = [
        ObservedBar(
            instrument=b.instrument,
            source=b.source,
            open_ms=b.open_ms,
            close_ms=b.close_ms,
            available_ms=(b.available_ms + 1 if b.close_ms == decision_ms else b.available_ms),
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            quote_volume=b.quote_volume,
            trade_count=b.trade_count,
        )
        for b in bars
    ]
    out_delayed_latest = compute_h5_features("ETHUSDT", decision_ms, delayed_latest)
    assert out_delayed_latest.diagnostics.bars_excluded_delayed_available == 2
    assert dict(out_delayed_latest.features) == dict(one_bar_earlier.features)
    assert out_delayed_latest.feature_available_ms == decision_ms - MS_15M

    # (d) Delayed intermediate perp bar creates a causal gap that resets trailing windows.
    gap_target_close = decision_ms - 2 * MS_5M
    delayed_mid = [
        ObservedBar(
            instrument=b.instrument,
            source=b.source,
            open_ms=b.open_ms,
            close_ms=b.close_ms,
            available_ms=(
                decision_ms + 10_000
                if (b.source == "perp" and b.close_ms == gap_target_close)
                else b.available_ms
            ),
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            quote_volume=b.quote_volume,
            trade_count=b.trade_count,
        )
        for b in bars
    ]
    out_mid_gap = compute_h5_features("ETHUSDT", decision_ms, delayed_mid)
    assert out_mid_gap.diagnostics.gap_resets == 1
    assert out_mid_gap.diagnostics.completed_4h_contiguous == 0
    assert out_mid_gap.features["g_t_er_4h"] is None
    assert out_mid_gap.missing_flags["g_t_er_4h"] is True

    # (e) Earlier bar arriving late (but still <= decision_ms) updates feature_available_ms accurately.
    eval_ms = decision_ms + 50_000
    late_but_causal = [
        ObservedBar(
            instrument=b.instrument,
            source=b.source,
            open_ms=b.open_ms,
            close_ms=b.close_ms,
            available_ms=(
                decision_ms + 25_000
                if (b.source == "spot" and b.close_ms == decision_ms)
                else b.available_ms
            ),
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            quote_volume=b.quote_volume,
            trade_count=b.trade_count,
        )
        for b in bars
    ]
    out_late_causal = compute_h5_features("ETHUSDT", eval_ms, late_but_causal)
    assert out_late_causal.per_feature_available_ms["g_t_basis_15m_bps"] == decision_ms + 25_000
    assert out_late_causal.per_feature_available_ms["g_t_er_4h"] == decision_ms
    assert out_late_causal.feature_available_ms == decision_ms + 25_000


def test_lookahead_and_holdout_cutoff_rejected_fail_closed() -> None:
    with pytest.raises(LookaheadError):
        ObservedBar(
            instrument="ETHUSDT",
            source="perp",
            open_ms=0,
            close_ms=MS_5M,
            available_ms=MS_5M - 1,  # available before close!
            open=Decimal("2000"),
            high=Decimal("2005"),
            low=Decimal("1995"),
            close=Decimal("2001"),
        )

    holdout_bar = ObservedBar(
        instrument="ETHUSDT",
        source="perp",
        open_ms=DEV_CUTOFF_MS - MS_5M,
        close_ms=DEV_CUTOFF_MS,
        available_ms=DEV_CUTOFF_MS,
        open=Decimal("2000"),
        high=Decimal("2005"),
        low=Decimal("1995"),
        close=Decimal("2001"),
    )
    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS - 1, [holdout_bar])

    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS, [])


# ---------------------------------------------------------------------------
# 4. Missingness vs legitimate zero, spot isolation, warmup, units, hygiene
# ---------------------------------------------------------------------------


def test_spot_missingness_preserves_perp_only_features() -> None:
    bars, decision_ms = build_full_warmup_eth_fixture(
        num_4h_bars=25, mode="TREND_PAUSE", include_spot=True, spot_missing_last_n_5m=3
    )
    h5 = compute_h5_features("ETHUSDT", decision_ms, bars)

    spot_features = {
        "g_t_basis_15m_bps",
        "g_t_basis_delta_15m_bps",
        "g_v_perp_spot_ret_diff_15m_bps",
    }
    for name in H5_FEATURE_NAMES:
        if name in spot_features:
            assert h5.features[name] is None
            assert h5.missing_flags[name] is True
        else:
            assert h5.features[name] is not None
            assert h5.missing_flags[name] is False


def test_distinguish_legitimate_zero_from_missing_and_zero_denominators() -> None:
    # Case A: Completely flat constant bars (O=H=L=C=2000, perp == spot, zero volume on pause):
    # - ATR_4h / ATR_1h / ATR_15m == 0 -> ratios dividing by ATR are None (missing=True)
    # - rv_long == 0 -> g_v_rv_ratio_1h is None (missing=True), NOT 999.0 sentinel!
    # - g_t_er_4h == 0.0 (missing=False), g_t_basis_15m_bps == 0.0 (missing=False),
    #   g_t_basis_delta_15m_bps == 0.0 (missing=False), g_v_perp_spot_ret_diff_15m_bps == 0.0 (missing=False),
    #   g_t_pause_qvol_rel_15m == 0.0 (missing=False when earlier bars had positive volume).
    n_5m = 25 * 48
    flat_bars: list[ObservedBar] = []
    for idx in range(n_5m):
        op = SYNTH_FULL_WARMUP_T0_MS + idx * MS_5M
        cl = op + MS_5M
        qvol = ZERO if idx >= n_5m - 12 else Decimal("100000")
        for src in ("perp", "spot"):
            flat_bars.append(
                ObservedBar(
                    instrument="ETHUSDT",
                    source=src,
                    open_ms=op,
                    close_ms=cl,
                    available_ms=cl,
                    open=Decimal("2000"),
                    high=Decimal("2000"),
                    low=Decimal("2000"),
                    close=Decimal("2000"),
                    volume=ZERO if qvol == ZERO else Decimal("50"),
                    quote_volume=qvol,
                    trade_count=100,
                )
            )
    decision_ms = SYNTH_FULL_WARMUP_T0_MS + n_5m * MS_5M
    out_flat = compute_h5_features("ETHUSDT", decision_ms, flat_bars)

    assert out_flat.features["g_t_er_4h"] == 0.0 and out_flat.missing_flags["g_t_er_4h"] is False
    assert (
        out_flat.features["g_t_basis_15m_bps"] == 0.0
        and out_flat.missing_flags["g_t_basis_15m_bps"] is False
    )
    assert (
        out_flat.features["g_t_basis_delta_15m_bps"] == 0.0
        and out_flat.missing_flags["g_t_basis_delta_15m_bps"] is False
    )
    assert (
        out_flat.features["g_v_perp_spot_ret_diff_15m_bps"] == 0.0
        and out_flat.missing_flags["g_v_perp_spot_ret_diff_15m_bps"] is False
    )
    assert (
        out_flat.features["g_t_pause_qvol_rel_15m"] == 0.0
        and out_flat.missing_flags["g_t_pause_qvol_rel_15m"] is False
    )

    # Undefined denominators MUST be missing (None + True), never 0.0 or 999.0.
    assert (
        out_flat.features["g_v_rv_ratio_1h"] is None
        and out_flat.missing_flags["g_v_rv_ratio_1h"] is True
    )
    assert (
        out_flat.features["g_t_ema_slope_4h_atr"] is None
        and out_flat.missing_flags["g_t_ema_slope_4h_atr"] is True
    )
    assert (
        out_flat.features["g_v_comp_streak_1h"] is None
        and out_flat.missing_flags["g_v_comp_streak_1h"] is True
    )

    # Case B: Legitimate zero rv_ratio (rv_short == 0, rv_long > 0), zero EMA slopes/stretch/coil
    # (constant closes with nonzero wicks so ATR > 0), and zero comp_streak (not compressed).
    # Build bars with active early volatility then flat closes with small wicks on last 7h -> rv_short=0, rv_long>0, ATR>0.
    mixed_bars: list[ObservedBar] = []
    for idx in range(n_5m):
        op = SYNTH_FULL_WARMUP_T0_MS + idx * MS_5M
        cl = op + MS_5M
        if idx < n_5m - 84:
            base = Decimal("2000") + Decimal("15") * Decimal((idx // 12) % 3)
            o, c = base, base + Decimal("2")
            h, lo = c + Decimal("3"), o - Decimal("3")
        else:
            o = c = Decimal("2010")
            h, lo = Decimal("2012"), Decimal("2008")
        mixed_bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=op,
                close_ms=cl,
                available_ms=cl,
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=Decimal("50"),
                quote_volume=Decimal("100000"),
                trade_count=100,
            )
        )
    out_mixed = compute_h5_features("ETHUSDT", decision_ms, mixed_bars)
    assert out_mixed.features["g_v_rv_ratio_1h"] == 0.0
    assert out_mixed.missing_flags["g_v_rv_ratio_1h"] is False

    # Constant closes with nonzero wicks over full warmup -> ATR > 0 while EMA slopes/stretch/coil == 0.0.
    wick_only_bars: list[ObservedBar] = [
        ObservedBar(
            instrument="ETHUSDT",
            source="perp",
            open_ms=SYNTH_FULL_WARMUP_T0_MS + idx * MS_5M,
            close_ms=SYNTH_FULL_WARMUP_T0_MS + (idx + 1) * MS_5M,
            available_ms=SYNTH_FULL_WARMUP_T0_MS + (idx + 1) * MS_5M,
            open=Decimal("2000"),
            high=Decimal("2002"),
            low=Decimal("1998"),
            close=Decimal("2000"),
            volume=Decimal("50"),
            quote_volume=Decimal("100000"),
            trade_count=100,
        )
        for idx in range(n_5m)
    ]
    out_wick = compute_h5_features("ETHUSDT", decision_ms, wick_only_bars)
    for zero_name in (
        "g_t_er_4h",
        "g_t_ema_slope_4h_atr",
        "g_t_ema_stretch_4h_atr",
        "g_t_ema_slope_1h_atr",
        "g_v_coil_ema_dist_1h_atr",
    ):
        assert out_wick.features[zero_name] == 0.0
        assert out_wick.missing_flags[zero_name] is False

    # Case C: Zero compression streak on trending/high-vol bar (warmed up -> 0.0, missing=False).
    trend_bars, trend_dec = build_full_warmup_eth_fixture(num_4h_bars=25, mode="TREND_PAUSE")
    # Make final 1h bar expand sharply so it is NOT compressed.
    expanded = []
    for b in trend_bars:
        if b.source == "perp" and b.close_ms > trend_dec - MS_1H:
            expanded.append(
                ObservedBar(
                    instrument=b.instrument,
                    source=b.source,
                    open_ms=b.open_ms,
                    close_ms=b.close_ms,
                    available_ms=b.available_ms,
                    open=b.open,
                    high=b.high + Decimal("120"),
                    low=b.low,
                    close=b.close + Decimal("110"),
                    volume=b.volume,
                    quote_volume=b.quote_volume,
                    trade_count=b.trade_count,
                )
            )
        else:
            expanded.append(b)
    out_uncomp = compute_h5_features("ETHUSDT", trend_dec, expanded)
    assert out_uncomp.features["g_v_comp_streak_1h"] == 0.0
    assert out_uncomp.missing_flags["g_v_comp_streak_1h"] is False

    # Case D: Zero trade_count on one bar in ticket window -> g_v_ticket_rel_15m missing.
    zero_tc = [
        ObservedBar(
            instrument=b.instrument,
            source=b.source,
            open_ms=b.open_ms,
            close_ms=b.close_ms,
            available_ms=b.available_ms,
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            quote_volume=b.quote_volume,
            trade_count=(
                0 if (b.source == "perp" and b.close_ms > trend_dec - MS_15M) else b.trade_count
            ),
        )
        for b in trend_bars
    ]
    out_zero_tc = compute_h5_features("ETHUSDT", trend_dec, zero_tc)
    assert out_zero_tc.features["g_v_ticket_rel_15m"] is None
    assert out_zero_tc.missing_flags["g_v_ticket_rel_15m"] is True


def test_units_normalization_and_invalid_unit_rejection() -> None:
    base_bars = build_shared_row_lookback_bars(include_spot=True, include_delayed_future_bars=False)
    ref = compute_h5_features("ETHUSDT", 1_300_000, base_bars)

    for unit, scale in (("s", 1 / 1000), ("us", 1000), ("ns", 1_000_000)):
        converted = []
        for b in base_bars:
            if unit == "s":
                op, cl, av = b.open_ms // 1000, b.close_ms // 1000, b.available_ms // 1000
            else:
                op, cl, av = (
                    b.open_ms * int(scale),
                    b.close_ms * int(scale),
                    b.available_ms * int(scale),
                )
            converted.append(
                {
                    "instrument": b.instrument,
                    "source": b.source,
                    "open_ms": op,
                    "close_ms": cl,
                    "available_ms": av,
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                    "quote_volume": b.quote_volume,
                    "trade_count": b.trade_count,
                    "time_unit": unit,
                }
            )
        out = compute_h5_features("ETHUSDT", 1_300_000, converted)
        assert dict(out.features) == dict(ref.features)
        assert out.feature_available_ms == ref.feature_available_ms

    with pytest.raises(ResearchError):
        normalize_timestamp_ms(1_500, time_unit="us")  # sub-millisecond remainder
    with pytest.raises(ResearchError):
        normalize_timestamp_ms(100, time_unit="minutes")
    with pytest.raises(ResearchError):
        normalize_timestamp_ms(True, time_unit="ms")
    with pytest.raises(ResearchError):
        # Wrong bar interval (1m instead of 5m) rejected cleanly.
        compute_h5_features(
            "ETHUSDT",
            1_300_000,
            [
                ObservedBar(
                    instrument="ETHUSDT",
                    source="perp",
                    open_ms=0,
                    close_ms=60_000,
                    available_ms=60_000,
                    open=Decimal("2000"),
                    high=Decimal("2001"),
                    low=Decimal("1999"),
                    close=Decimal("2000"),
                )
            ],
        )


def test_nonfinite_and_duplicate_policies() -> None:
    bars, decision_ms = build_full_warmup_eth_fixture(num_4h_bars=25, mode="TREND_PAUSE")
    baseline = compute_h5_features("ETHUSDT", decision_ms, bars)

    # Exact duplicates are deduplicated idempotently.
    with_exact_dups = list(bars) + [bars[-1], bars[-2]]
    out_exact = compute_h5_features("ETHUSDT", decision_ms, with_exact_dups)
    assert out_exact.diagnostics.duplicate_exact_deduped == 2
    assert dict(out_exact.features) == dict(baseline.features)

    # Conflicting duplicate on spot bar: MASK_CONFLICTING masks only spot; REJECT_CONFLICTING raises.
    last_spot = next(b for b in bars if b.source == "spot" and b.close_ms == decision_ms)
    conflicting_spot = ObservedBar(
        instrument=last_spot.instrument,
        source="spot",
        open_ms=last_spot.open_ms,
        close_ms=last_spot.close_ms,
        available_ms=last_spot.available_ms,
        open=last_spot.open,
        high=last_spot.high + Decimal("5.00"),
        low=last_spot.low,
        close=last_spot.close + Decimal("2.00"),
        volume=last_spot.volume,
        quote_volume=last_spot.quote_volume,
        trade_count=last_spot.trade_count,
    )
    out_masked = compute_h5_features("ETHUSDT", decision_ms, list(bars) + [conflicting_spot])
    assert out_masked.diagnostics.duplicate_conflicting_masked == 1
    assert out_masked.features["g_t_basis_15m_bps"] is None
    assert out_masked.missing_flags["g_t_basis_15m_bps"] is True
    assert out_masked.features["g_t_er_4h"] == baseline.features["g_t_er_4h"]

    strict_cfg = H5FeatureConfig(duplicate_policy="REJECT_CONFLICTING")
    with pytest.raises(ResearchError):
        compute_h5_features(
            "ETHUSDT", decision_ms, list(bars) + [conflicting_spot], config=strict_cfg
        )

    # Nonfinite NaN/Inf in spot masks only spot features; never produces NaN/Inf.
    nan_spot_bars = [
        (
            ObservedBar(
                instrument=b.instrument,
                source="spot",
                open_ms=b.open_ms,
                close_ms=b.close_ms,
                available_ms=b.available_ms,
                open=float("nan"),
                high=float("inf"),
                low=b.low,
                close=b.close,
            )
            if (b.source == "spot" and b.close_ms == decision_ms)
            else b
        )
        for b in bars
    ]
    out_nan_spot = compute_h5_features("ETHUSDT", decision_ms, nan_spot_bars)
    assert out_nan_spot.diagnostics.nonfinite_or_invalid_spot_masked == 1
    assert out_nan_spot.features["g_t_basis_15m_bps"] is None
    assert out_nan_spot.features["g_t_er_4h"] == baseline.features["g_t_er_4h"]

    # Nonfinite perp bar masks perp slot and triggers gap reset cleanly.
    nan_perp_bars = [
        (
            ObservedBar(
                instrument=b.instrument,
                source="perp",
                open_ms=b.open_ms,
                close_ms=b.close_ms,
                available_ms=b.available_ms,
                open=b.open,
                high=b.high,
                low=b.low,
                close=float("-inf"),
            )
            if (b.source == "perp" and b.close_ms == decision_ms - MS_5M)
            else b
        )
        for b in bars
    ]
    out_nan_perp = compute_h5_features("ETHUSDT", decision_ms, nan_perp_bars)
    assert out_nan_perp.diagnostics.nonfinite_or_invalid_perp_masked == 1
    assert out_nan_perp.diagnostics.gap_resets == 1
    assert out_nan_perp.features["g_t_er_4h"] is None

    # Inverted OHLC (low > high) and negative price in spot bar are masked cleanly.
    bad_ohlc_spot = [
        (
            ObservedBar(
                instrument=b.instrument,
                source="spot",
                open_ms=b.open_ms,
                close_ms=b.close_ms,
                available_ms=b.available_ms,
                open=Decimal("2000"),
                high=Decimal("1990"),
                low=Decimal("2010"),
                close=Decimal("-5"),
            )
            if (b.source == "spot" and b.close_ms == decision_ms)
            else b
        )
        for b in bars
    ]
    out_bad_ohlc = compute_h5_features("ETHUSDT", decision_ms, bad_ohlc_spot)
    assert out_bad_ohlc.diagnostics.nonfinite_or_invalid_spot_masked == 1
    assert out_bad_ohlc.features["g_t_basis_15m_bps"] is None
    assert out_bad_ohlc.features["g_t_er_4h"] == baseline.features["g_t_er_4h"]

    # Out-of-order (reversed) input bar delivery yields bit-for-bit identical features.
    out_reversed = compute_h5_features("ETHUSDT", decision_ms, list(reversed(bars)))
    assert dict(out_reversed.features) == dict(baseline.features)
    assert dict(out_reversed.missing_flags) == dict(baseline.missing_flags)
    assert out_reversed.feature_available_ms == baseline.feature_available_ms


# ---------------------------------------------------------------------------
# 5. Immutability, stable feature names, row-join identity, adapter & interop
# ---------------------------------------------------------------------------


def test_immutability_stable_names_row_join_identity_and_batch_adapter() -> None:
    row = make_shared_invented_row()
    bars = build_shared_row_lookback_bars()
    h5 = compute_h5_features_for_row(row, bars)

    # Stable ordered feature names, namespaced g_t_* / g_v_*.
    assert tuple(h5.features.keys()) == H5_FEATURE_NAMES
    assert tuple(h5.missing_flags.keys()) == H5_FEATURE_NAMES
    assert all(k.startswith("g_t_") for k in H5_GT_FEATURE_NAMES)
    assert all(k.startswith("g_v_") for k in H5_GV_FEATURE_NAMES)

    # Immutable output mappings.
    with pytest.raises(TypeError):
        h5.features["g_t_er_4h"] = 0.5  # type: ignore[index]
    with pytest.raises(TypeError):
        h5.missing_flags["g_t_er_4h"] = False  # type: ignore[index]

    # Identity mismatch rejected fail-closed.
    wrong_asset_row = make_shared_invented_row()
    wrong_asset_row["asset"] = "BTCUSDT"
    with pytest.raises(ResearchError):
        join_h5_features_to_row(wrong_asset_row, h5)

    wrong_dec_row = make_shared_invented_row()
    wrong_dec_row["decision_ms"] = 1_300_001
    with pytest.raises(ResearchError):
        join_h5_features_to_row(wrong_dec_row, h5)

    # Key collision with existing row feature rejected by default.
    colliding_row = make_shared_invented_row()
    colliding_row["features"]["g_t_er_4h"] = 0.25
    colliding_row["missing_flags"]["g_t_er_4h"] = False
    with pytest.raises(ResearchError):
        join_h5_features_to_row(colliding_row, h5)

    # Invalid row clocks rejected fail-closed.
    bad_origin = make_shared_invented_row()
    bad_origin["origin_ms"] = bad_origin["decision_ms"] + 1
    with pytest.raises(LookaheadError):
        compute_h5_features_for_row(bad_origin, bars)

    bad_avail = make_shared_invented_row()
    bad_avail["feature_available_ms"] = bad_avail["decision_ms"] + 1
    with pytest.raises(LookaheadError):
        compute_h5_features_for_row(bad_avail, bars)

    # Batch adapter preserves order, population, and immutability across multiple rows.
    row2 = make_shared_invented_row()
    row2["episode_id"] = "E2"
    row2["episode_group"] = "G2"
    batch_in = [row, row2]
    batch_snap = copy.deepcopy(batch_in)
    batch_out = adapt_h12_rows_with_h5(batch_in, bars)
    assert batch_in == batch_snap
    assert len(batch_out) == 2
    assert [r["episode_id"] for r in batch_out] == ["E1", "E2"]
    assert (
        batch_out[0]["features"]["g_t_basis_15m_bps"]
        == batch_out[1]["features"]["g_t_basis_15m_bps"]
    )


def test_s1b_market_record_adapter_interoperability() -> None:
    prov = MarketProvenance(
        source_backend="SYNTHETIC_MEMORY",
        source_paths=("memory://eth_perp_5m",),
        availability_basis="ARCHIVE_FINAL_BAR",
        source_time_unit="ms",
    )
    qual = MarketQuality(is_complete=True)
    recs = [
        MarketRecord(
            instrument="ETHUSDT",
            source="perp/klines/5m",
            event_time_ms=cl,
            interval_open_ms=op,
            interval_close_ms=cl,
            available_ms=cl,
            time_unit="ms",
            value={
                "open": Decimal("2000"),
                "high": Decimal("2010"),
                "low": Decimal("1995"),
                "close": Decimal("2005"),
                "volume": Decimal("100"),
                "quote_volume": Decimal("200500"),
                "trade_count": 125,
            },
            quality=qual,
            provenance=prov,
        )
        for op, cl in ((0, 300_000), (300_000, 600_000), (600_000, 900_000))
    ]
    spot_recs = [
        MarketRecord(
            instrument="ETHUSDT",
            source="spot/klines/5m",
            event_time_ms=cl,
            interval_open_ms=op,
            interval_close_ms=cl,
            available_ms=cl,
            time_unit="ms",
            value={
                "open": Decimal("2000"),
                "high": Decimal("2008"),
                "low": Decimal("1994"),
                "close": Decimal("2004"),
                "volume": Decimal("90"),
                "quote_volume": Decimal("180360"),
                "trade_count": 110,
            },
            quality=qual,
            provenance=prov,
        )
        for op, cl in ((0, 300_000), (300_000, 600_000), (600_000, 900_000))
    ]
    observed = [ObservedBar.from_market_record(r, source_role="perp") for r in recs] + [
        ObservedBar.from_market_record(r, source_role="spot") for r in spot_recs
    ]
    h5 = compute_h5_features("ETHUSDT", 900_000, observed)
    assert h5.missing_flags["g_t_basis_15m_bps"] is False
    assert h5.features["g_t_basis_15m_bps"] == pytest.approx(
        float(Decimal("10000") * Decimal("1") / Decimal("2004")), rel=1e-12
    )
    assert h5.feature_available_ms == 900_000


def test_manifest_verification_bundle_and_h5b_handoff_contract() -> None:
    specs = build_feature_manifest()
    assert tuple(s.name for s in specs) == H5_FEATURE_NAMES
    assert len(specs) == 17
    for s in specs:
        assert s.unit
        assert s.window_description
        assert s.warmup_description
        assert s.availability_rule
        assert s.missingness_rule
        assert s.zero_semantics
        assert G_SOURCE_PIN_COMMIT in s.g_source_ref
        assert s.h12_overlap_note
        assert s.incremental_info_note

    man = manifest_as_dict()
    assert man["contract_version"] == H5_CONTRACT_VERSION
    assert man["g_source_pin"]["commit"] == G_SOURCE_PIN_COMMIT
    assert man["g_source_pin"]["historical_result_claimed"] is False
    assert man["efficacy_claim"] == "NONE_H5A_CAUSAL_DESIGN_ONLY"

    h5b = build_h5b_ablation_spec()
    assert h5b["efficacy_or_alpha_claim"] == "NONE"
    assert h5b["holdout_policy"] == "STRICTLY_EXCLUDED_GE_2026_05_01_UTC"
    assert [a["arm_id"] for a in h5b["same_origin_ablation"]["feature_arms"]] == [
        "H12_BASELINE",
        "H12_PLUS_GT",
        "H12_PLUS_GV",
        "H12_PLUS_GT_GV",
    ]
    assert h5b["native_learner_population_challenge"]["generator_kind"] == "LEARNED"

    # Bundle reproducibility and determinism.
    b1 = build_h5a_verification_bundle()
    b2 = build_h5a_verification_bundle()
    assert b1["bundle_sha256"] == b2["bundle_sha256"]
    assert (
        b1["shared_invented_row_case"]["input_row"]["episode_id"]
        == SHARED_INVENTED_H12_ROW["episode_id"]
    )


# ---------------------------------------------------------------------------
# 6. F-H5A-04 — Immutable global Holdout cutoff & custom stricter cutoff tests
# ---------------------------------------------------------------------------


def _mk_pre_cutoff_15m_bars(end_ms: int) -> list[ObservedBar]:
    """Build 3 contiguous synthetic 5m perp+spot bars closing at ``end_ms`` (a 15m boundary)."""
    bars: list[ObservedBar] = []
    start_ms = end_ms - MS_15M
    for idx in range(3):
        op = start_ms + idx * MS_5M
        cl = op + MS_5M
        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=op,
                close_ms=cl,
                available_ms=cl,
                open=Decimal("2000") + Decimal(idx),
                high=Decimal("2005") + Decimal(idx),
                low=Decimal("1998") + Decimal(idx),
                close=Decimal("2002") + Decimal(idx),
                volume=Decimal("100"),
                quote_volume=Decimal("200000"),
                trade_count=100,
            )
        )
        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="spot",
                open_ms=op,
                close_ms=cl,
                available_ms=cl,
                open=Decimal("1999") + Decimal(idx),
                high=Decimal("2004") + Decimal(idx),
                low=Decimal("1997") + Decimal(idx),
                close=Decimal("2001") + Decimal(idx),
                volume=Decimal("90"),
                quote_volume=Decimal("180000"),
                trade_count=90,
            )
        )
    return bars


def _mk_dummy_diagnostics() -> H5FeatureDiagnostics:
    return H5FeatureDiagnostics(
        contract_version=H5_CONTRACT_VERSION,
        g_source_pin=G_SOURCE_PIN_COMMIT,
        bars_input_total=0,
        bars_excluded_future_close=0,
        bars_excluded_delayed_available=0,
        bars_excluded_other_asset=0,
        duplicate_exact_deduped=0,
        duplicate_conflicting_masked=0,
        nonfinite_or_invalid_perp_masked=0,
        nonfinite_or_invalid_spot_masked=0,
        gap_resets=0,
        completed_5m_contiguous=0,
        completed_15m_contiguous=0,
        completed_1h_contiguous=0,
        completed_4h_contiguous=0,
    )


def test_f_h5a_04_config_max_allowed_ms_cannot_widen_global_dev_cutoff() -> None:
    # Widening by even 1 ms MUST fail closed with ResearchError.
    with pytest.raises(ResearchError):
        H5FeatureConfig(max_allowed_ms=DEV_CUTOFF_MS + 1)
    with pytest.raises(ResearchError):
        resolve_effective_cutoff_ms(DEV_CUTOFF_MS + 1)
    with pytest.raises(ResearchError):
        normalize_timestamp_ms(1_300_000, max_allowed_ms=DEV_CUTOFF_MS + 1)
    with pytest.raises(ResearchError):
        validate_h12_row(make_shared_invented_row(), max_allowed_ms=DEV_CUTOFF_MS + 1)

    # Exact global DEV_CUTOFF_MS is accepted and works for legal pre-cutoff synthetic data.
    cfg_exact = H5FeatureConfig(max_allowed_ms=DEV_CUTOFF_MS)
    assert cfg_exact.max_allowed_ms == DEV_CUTOFF_MS
    legal_end_ms = DEV_CUTOFF_MS - MS_15M
    legal_bars = _mk_pre_cutoff_15m_bars(legal_end_ms)
    out = compute_h5_features("ETHUSDT", legal_end_ms, legal_bars, config=cfg_exact)
    assert out.decision_ms == legal_end_ms < DEV_CUTOFF_MS
    assert out.feature_available_ms == legal_end_ms < DEV_CUTOFF_MS
    assert out.features["g_t_basis_15m_bps"] is not None
    assert out.missing_flags["g_t_basis_15m_bps"] is False
    for av in out.per_feature_available_ms.values():
        assert av is None or av < DEV_CUTOFF_MS


def test_f_h5a_04_stricter_custom_cutoff_accepted_and_enforced() -> None:
    custom_cutoff = 1_704_100_000_000  # strictly earlier than DEV_CUTOFF_MS
    assert custom_cutoff < DEV_CUTOFF_MS
    cfg_strict = H5FeatureConfig(max_allowed_ms=custom_cutoff)
    assert cfg_strict.max_allowed_ms == custom_cutoff

    legal_end_ms = (custom_cutoff // MS_15M) * MS_15M - MS_15M
    legal_bars = _mk_pre_cutoff_15m_bars(legal_end_ms)
    out_ok = compute_h5_features("ETHUSDT", legal_end_ms, legal_bars, config=cfg_strict)
    assert out_ok.feature_available_ms == legal_end_ms < custom_cutoff

    # decision_ms == custom_cutoff rejected.
    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", custom_cutoff, legal_bars, config=cfg_strict)

    # bar.close_ms == custom_cutoff rejected even when decision_ms < custom_cutoff.
    cutoff_bar = ObservedBar(
        instrument="ETHUSDT",
        source="perp",
        open_ms=custom_cutoff - MS_5M,
        close_ms=custom_cutoff,
        available_ms=custom_cutoff,
        open=Decimal("2000"),
        high=Decimal("2005"),
        low=Decimal("1995"),
        close=Decimal("2001"),
    )
    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", legal_end_ms, [*legal_bars, cutoff_bar], config=cfg_strict)

    # Stricter custom cutoff enforced in join_h5_features_to_row as well.
    row_at_legal = make_shared_invented_row()
    row_at_legal["origin_ms"] = legal_end_ms - MS_5M
    row_at_legal["decision_ms"] = legal_end_ms
    row_at_legal["feature_available_ms"] = legal_end_ms
    joined_ok = join_h5_features_to_row(row_at_legal, out_ok, max_allowed_ms=custom_cutoff)
    assert joined_ok["feature_available_ms"] == legal_end_ms < custom_cutoff

    # Tightening join cutoff to legal_end_ms rejects out_ok (exclusive bound).
    with pytest.raises(LookaheadError):
        join_h5_features_to_row(row_at_legal, out_ok, max_allowed_ms=legal_end_ms)


def test_f_h5a_04_independent_runtime_enforcement_for_decision_and_bars() -> None:
    # decision_ms == DEV_CUTOFF_MS rejected at all entrypoints.
    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS, [])

    holdout_row = make_shared_invented_row()
    holdout_row["origin_ms"] = DEV_CUTOFF_MS - MS_5M
    holdout_row["decision_ms"] = DEV_CUTOFF_MS
    holdout_row["feature_available_ms"] = DEV_CUTOFF_MS - MS_5M
    with pytest.raises(LookaheadError):
        compute_h5_features_for_row(holdout_row, [])
    with pytest.raises(LookaheadError):
        adapt_h12_rows_with_h5([holdout_row], [])

    # bar.close_ms == DEV_CUTOFF_MS rejected even when decision_ms < DEV_CUTOFF_MS.
    bar_at_cutoff = ObservedBar(
        instrument="ETHUSDT",
        source="perp",
        open_ms=DEV_CUTOFF_MS - MS_5M,
        close_ms=DEV_CUTOFF_MS,
        available_ms=DEV_CUTOFF_MS,
        open=Decimal("2000"),
        high=Decimal("2005"),
        low=Decimal("1995"),
        close=Decimal("2001"),
    )
    with pytest.raises(LookaheadError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS - MS_5M, [bar_at_cutoff])

    # Tampered config bypassing __post_init__ MUST still fail closed in runtime paths.
    tampered_cfg = H5FeatureConfig()
    object.__setattr__(tampered_cfg, "max_allowed_ms", DEV_CUTOFF_MS + MS_5M + 1)
    with pytest.raises(ResearchError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS, [bar_at_cutoff], config=tampered_cfg)
    with pytest.raises(ResearchError):
        compute_h5_features("ETHUSDT", DEV_CUTOFF_MS - MS_5M, [bar_at_cutoff], config=tampered_cfg)
    with pytest.raises(ResearchError):
        compute_h5_features_for_row(holdout_row, [bar_at_cutoff], config=tampered_cfg)
    with pytest.raises(ResearchError):
        adapt_h12_rows_with_h5([holdout_row], [bar_at_cutoff], config=tampered_cfg)


def test_f_h5a_04_output_and_join_boundaries_reject_holdout_and_external_bypasses() -> None:
    empty_feats: dict[str, float | None] = {name: None for name in H5_FEATURE_NAMES}
    all_missing: dict[str, bool] = {name: True for name in H5_FEATURE_NAMES}
    none_avails: dict[str, int | None] = {name: None for name in H5_FEATURE_NAMES}
    diag = _mk_dummy_diagnostics()

    # Valid all-missing output keeps None availability (does not invent availability).
    valid_empty = H5FeatureOutput(
        asset="ETHUSDT",
        decision_ms=DEV_CUTOFF_MS - MS_5M,
        features=empty_feats,
        missing_flags=all_missing,
        feature_available_ms=None,
        per_feature_available_ms=none_avails,
        config_digest=H5FeatureConfig().digest(),
        diagnostics=diag,
    )
    assert valid_empty.feature_available_ms is None

    # Invented feature_available_ms when all features are None is rejected.
    with pytest.raises(ResearchError):
        H5FeatureOutput(
            asset="ETHUSDT",
            decision_ms=DEV_CUTOFF_MS - MS_5M,
            features=empty_feats,
            missing_flags=all_missing,
            feature_available_ms=DEV_CUTOFF_MS - MS_5M,
            per_feature_available_ms=none_avails,
            config_digest=H5FeatureConfig().digest(),
            diagnostics=diag,
        )

    # Constructed H5FeatureOutput with decision_ms == DEV_CUTOFF_MS rejected.
    with pytest.raises(LookaheadError):
        H5FeatureOutput(
            asset="ETHUSDT",
            decision_ms=DEV_CUTOFF_MS,
            features=empty_feats,
            missing_flags=all_missing,
            feature_available_ms=None,
            per_feature_available_ms=none_avails,
            config_digest=H5FeatureConfig().digest(),
            diagnostics=diag,
        )

    # Constructed H5FeatureOutput with feature_available_ms / per_feature_available_ms >= DEV_CUTOFF_MS rejected.
    one_present_feats = dict(empty_feats)
    one_present_feats["g_t_basis_15m_bps"] = 5.0
    one_present_flags = dict(all_missing)
    one_present_flags["g_t_basis_15m_bps"] = False
    holdout_per_avails = dict(none_avails)
    holdout_per_avails["g_t_basis_15m_bps"] = DEV_CUTOFF_MS

    with pytest.raises(LookaheadError):
        H5FeatureOutput(
            asset="ETHUSDT",
            decision_ms=DEV_CUTOFF_MS - 1,
            features=one_present_feats,
            missing_flags=one_present_flags,
            feature_available_ms=DEV_CUTOFF_MS,
            per_feature_available_ms=holdout_per_avails,
            config_digest=H5FeatureConfig().digest(),
            diagnostics=diag,
        )

    # External / duck-typed output injecting Holdout availability into join_h5_features_to_row is rejected.
    row_near_cutoff = make_shared_invented_row()
    row_near_cutoff["origin_ms"] = DEV_CUTOFF_MS - MS_15M
    row_near_cutoff["decision_ms"] = DEV_CUTOFF_MS - 1
    row_near_cutoff["feature_available_ms"] = DEV_CUTOFF_MS - MS_5M

    fake_holdout_output = SimpleNamespace(
        asset="ETHUSDT",
        decision_ms=DEV_CUTOFF_MS - 1,
        features=one_present_feats,
        missing_flags=one_present_flags,
        feature_available_ms=DEV_CUTOFF_MS,
        per_feature_available_ms=holdout_per_avails,
    )
    with pytest.raises(LookaheadError):
        validate_h5_output_bounds(fake_holdout_output)
    with pytest.raises(LookaheadError):
        join_h5_features_to_row(row_near_cutoff, fake_holdout_output)  # type: ignore[arg-type]

    # External / duck-typed output hiding Holdout per-feature availability behind a legal aggregate is rejected.
    fake_sneaky_per_avail = SimpleNamespace(
        asset="ETHUSDT",
        decision_ms=DEV_CUTOFF_MS - 1,
        features=one_present_feats,
        missing_flags=one_present_flags,
        feature_available_ms=DEV_CUTOFF_MS - MS_5M,
        per_feature_available_ms=holdout_per_avails,
    )
    with pytest.raises(LookaheadError):
        join_h5_features_to_row(row_near_cutoff, fake_sneaky_per_avail)  # type: ignore[arg-type]

    # External / duck-typed output with decision_ms == DEV_CUTOFF_MS cannot widen join_h5_features_to_row.
    fake_holdout_decision = SimpleNamespace(
        asset="ETHUSDT",
        decision_ms=DEV_CUTOFF_MS,
        features=empty_feats,
        missing_flags=all_missing,
        feature_available_ms=None,
        per_feature_available_ms=none_avails,
    )
    holdout_row = make_shared_invented_row()
    holdout_row["origin_ms"] = DEV_CUTOFF_MS - MS_5M
    holdout_row["decision_ms"] = DEV_CUTOFF_MS
    holdout_row["feature_available_ms"] = DEV_CUTOFF_MS - MS_5M
    with pytest.raises(LookaheadError):
        join_h5_features_to_row(holdout_row, fake_holdout_decision)  # type: ignore[arg-type]

    # Passing max_allowed_ms > DEV_CUTOFF_MS to join_h5_features_to_row fails closed with ResearchError.
    legal_out = compute_h5_features(
        "ETHUSDT", DEV_CUTOFF_MS - MS_15M, _mk_pre_cutoff_15m_bars(DEV_CUTOFF_MS - MS_15M)
    )
    legal_row = make_shared_invented_row()
    legal_row["origin_ms"] = DEV_CUTOFF_MS - 2 * MS_15M
    legal_row["decision_ms"] = DEV_CUTOFF_MS - MS_15M
    legal_row["feature_available_ms"] = DEV_CUTOFF_MS - MS_15M
    with pytest.raises(ResearchError):
        join_h5_features_to_row(legal_row, legal_out, max_allowed_ms=DEV_CUTOFF_MS + 1)

    # Tampered real H5FeatureOutput mutated via object.__setattr__ is still rejected at join boundary.
    tampered_out = compute_h5_features(
        "ETHUSDT", DEV_CUTOFF_MS - MS_15M, _mk_pre_cutoff_15m_bars(DEV_CUTOFF_MS - MS_15M)
    )
    object.__setattr__(tampered_out, "feature_available_ms", DEV_CUTOFF_MS)
    with pytest.raises(LookaheadError):
        join_h5_features_to_row(legal_row, tampered_out)
