"""Offline synthetic tests for s2_mech_features (causality, H5-A parity, SOL cadence, gaps)."""

from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path

import pytest
from quant_research.r22.s2_h5_contracts import DEV_CUTOFF_MS, H5_FEATURE_NAMES, ObservedBar
from quant_research.r22.s2_h5_features import compute_h5_features
from quant_research.r22.s2_mech_contracts import (
    DEV_START_MS,
    M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS,
    MS_4H,
    MS_5M,
)
from quant_research.r22.s2_mech_features import (
    FundingObservation,
    StreamSlot5m,
    extract_mech_features_from_slots,
    load_feature_cache,
    save_feature_cache,
)
from quant_research.records import LookaheadError


def _make_synthetic_slots(
    asset: str,
    n_4h_bars: int,
    *,
    start_ms: int = DEV_START_MS,
    spot_missing_4h_idx: int | None = None,
    prem_missing_4h_idx: int | None = None,
    breakout_at_4h_idx: int | None = None,
    spike_reject_at_4h_idx: int | None = None,
) -> tuple[list[StreamSlot5m], list[ObservedBar]]:
    """Generate deterministic 5m synthetic perp+spot+premium slots."""
    slots: list[StreamSlot5m] = []
    h5_bars: list[ObservedBar] = []
    n_5m = n_4h_bars * 48
    px = 1000.0
    for i in range(n_5m):
        h4_idx = i // 48
        sub_idx = i % 48
        om = start_ms + i * MS_5M
        cm = om + MS_5M

        # Gentle sinusoidal regime + volatility compression then expansion
        amp = 0.25 if (breakout_at_4h_idx is not None and h4_idx < breakout_at_4h_idx) else 1.5
        delta = amp * math.sin(i * 0.17) + 0.08 * math.cos(i * 0.05)
        if breakout_at_4h_idx is not None and h4_idx == breakout_at_4h_idx:
            delta += 1.2  # Strong upside breakout bar

        op = round(px, 2)
        cl = round(max(10.0, px + delta), 2)
        hi = round(max(op, cl) + 0.4 + (0.2 if sub_idx % 3 == 0 else 0.0), 2)
        lo = round(min(op, cl) - 0.35, 2)

        if spike_reject_at_4h_idx is not None and h4_idx == spike_reject_at_4h_idx:
            if sub_idx == 20:
                hi = round(max(op, cl) + 45.0, 2)
            elif sub_idx == 47:
                cl = round(lo + 0.2, 2)

        px = cl
        vol = round(120.0 + (i % 13) * 5.0, 2)
        qvol = round(vol * cl, 2)
        tc = 100 + (i % 17)

        perp_bar = ObservedBar(
            instrument=asset,
            source="perp",
            open_ms=om,
            close_ms=cm,
            available_ms=cm,
            open=Decimal(f"{op:.2f}"),
            high=Decimal(f"{hi:.2f}"),
            low=Decimal(f"{lo:.2f}"),
            close=Decimal(f"{cl:.2f}"),
            volume=Decimal(f"{vol:.2f}"),
            quote_volume=Decimal(f"{qvol:.2f}"),
            trade_count=tc,
        )
        h5_bars.append(perp_bar)

        spot_bar: ObservedBar | None = None
        if spot_missing_4h_idx is None or h4_idx != spot_missing_4h_idx:
            # Deterministic small basis varying with time
            basis_mult = 1.0 + 0.0005 * math.sin(h4_idx * 0.3)
            s_op = round(op / basis_mult, 2)
            s_cl = round(cl / basis_mult, 2)
            s_hi = round(max(s_op, s_cl, hi / basis_mult), 2)
            s_lo = round(min(s_op, s_cl, lo / basis_mult), 2)
            spot_bar = ObservedBar(
                instrument=asset,
                source="spot",
                open_ms=om,
                close_ms=cm,
                available_ms=cm,
                open=Decimal(f"{s_op:.2f}"),
                high=Decimal(f"{s_hi:.2f}"),
                low=Decimal(f"{s_lo:.2f}"),
                close=Decimal(f"{s_cl:.2f}"),
                volume=Decimal(f"{vol * 0.8:.2f}"),
                quote_volume=Decimal(f"{vol * 0.8 * s_cl:.2f}"),
                trade_count=tc,
            )
            h5_bars.append(spot_bar)

        prem_val: float | None = None
        prem_av: int | None = None
        if prem_missing_4h_idx is None or h4_idx != prem_missing_4h_idx:
            prem_val = 0.0004 * math.sin(h4_idx * 0.3) + 0.0001
            prem_av = cm

        slots.append(
            StreamSlot5m(
                perp=perp_bar,
                spot=spot_bar,
                premium_close=prem_val,
                premium_available_ms=prem_av,
            )
        )
    return slots, h5_bars


def test_streaming_engine_matches_h5_features_exactly():
    """All 17 H5-A features from StreamingMechFeatureEngine must match compute_h5_features."""
    slots, h5_bars = _make_synthetic_slots("ETHUSDT", n_4h_bars=30, spot_missing_4h_idx=15)
    eval_start = DEV_START_MS + 20 * MS_4H
    mech_rows = extract_mech_features_from_slots("ETHUSDT", slots, eval_start_ms=eval_start)
    assert len(mech_rows) == 11  # bars closing at 20..30 * MS_4H

    for row in (mech_rows[0], mech_rows[5], mech_rows[-1]):
        ref = compute_h5_features("ETHUSDT", row.decision_ms, h5_bars)
        for name in H5_FEATURE_NAMES:
            got = row.features[name]
            exp = ref.features[name]
            assert row.missing_flags[name] == ref.missing_flags[name], f"Missing flag mismatch {name}"
            if exp is None:
                assert got is None, f"Expected None for {name}, got {got}"
            else:
                assert got is not None, f"Unexpected None for {name}"
                assert abs(got - exp) < 1e-11, f"Parity mismatch for {name}: {got} vs {exp}"


def test_late_ms_funding_and_prefix_invariance_zero_lookahead():
    """Late-ms Binance funding at decision_ms + 15ms MUST NOT leak into decision_ms."""
    slots, _ = _make_synthetic_slots("SOLUSDT", n_4h_bars=25)
    t_target = DEV_START_MS + 20 * MS_4H  # 00/08/16 UTC clock
    funding = [
        # Strictly earlier released settlement (8h cadence)
        FundingObservation(t_target - 2 * MS_4H, t_target - 2 * MS_4H, 0.0001, 8),
        # Late-ms settlement 15ms AFTER t_target -> MUST NOT be visible at t_target!
        FundingObservation(t_target + 15, t_target + 15, 0.0099, 4),
    ]
    rows_a = extract_mech_features_from_slots(
        "SOLUSDT", slots, funding_events=funding, eval_start_ms=t_target
    )
    row_at_t = rows_a[0]
    row_after_t = rows_a[1]
    assert row_at_t.decision_ms == t_target
    assert row_at_t.features["m3_funding_last_bps"] == pytest.approx(1.0)
    assert row_at_t.features["m3_funding_interval_hours"] == 8.0
    assert row_at_t.feature_available_ms is not None and row_at_t.feature_available_ms <= t_target

    # Only on the NEXT 4H clock (t_target + 4H) does the 0.0099 4h-cadence settlement appear!
    assert row_after_t.features["m3_funding_last_bps"] == pytest.approx(99.0)
    assert row_after_t.features["m3_funding_interval_hours"] == 4.0
    # Annualized rate respects dynamic 4h interval: 0.0099 * (24/4) * 365 * 100
    assert row_after_t.features["m3_funding_ann_rate_pct"] == pytest.approx(
        0.0099 * 6.0 * 365.0 * 100.0
    )

    # Prefix invariance: perturb all slots strictly AFTER t_target -> row_at_t is byte-identical!
    slots_perturbed = list(slots)
    cut_5m = 20 * 48
    for idx in range(cut_5m, len(slots_perturbed)):
        p = slots_perturbed[idx].perp
        slots_perturbed[idx] = StreamSlot5m(
            perp=ObservedBar(
                instrument=p.instrument,
                source="perp",
                open_ms=p.open_ms,
                close_ms=p.close_ms,
                available_ms=p.available_ms,
                open=p.open * Decimal("2"),
                high=p.high * Decimal("2"),
                low=p.low * Decimal("2"),
                close=p.close * Decimal("2"),
                volume=p.volume,
                quote_volume=p.quote_volume,
                trade_count=p.trade_count,
            ),
            spot=None,
            premium_close=0.05,
            premium_available_ms=p.close_ms,
        )
    rows_b = extract_mech_features_from_slots(
        "SOLUSDT", slots_perturbed, funding_events=funding, eval_start_ms=t_target
    )
    assert rows_b[0] == row_at_t


def test_missing_spot_premium_fail_closed_and_unsupported_microstructure_always_none():
    """Missing spot/premium fail closed; unsupported M2 microstructure fields stay None."""
    slots, _ = _make_synthetic_slots(
        "BTCUSDT",
        n_4h_bars=75,
        spot_missing_4h_idx=70,
        prem_missing_4h_idx=72,
        spike_reject_at_4h_idx=71,
    )
    # Supply 35 released funding observations so m3_funding_zscore_30d is live
    funding = [
        FundingObservation(
            DEV_START_MS + k * 2 * MS_4H,
            DEV_START_MS + k * 2 * MS_4H,
            0.0001 + 0.00005 * math.sin(k),
            8,
        )
        for k in range(1, 38)
    ]
    rows = extract_mech_features_from_slots(
        "BTCUSDT", slots, funding_events=funding, eval_start_ms=DEV_START_MS + 69 * MS_4H
    )
    by_idx = {round((r.decision_ms - DEV_START_MS) / MS_4H) - 1: r for r in rows}

    # On bar 70 (missing spot): spot basis fails closed, perp features & premium survive
    r70 = by_idx[70]
    assert r70.features["m3_basis_close_bps"] is None
    assert r70.features["m3_basis_twap_4h_bps"] is None
    assert r70.missing_flags["m3_basis_twap_4h_bps"] is True
    assert r70.features["m3_premium_twap_4h_bps"] is not None

    # On bar 71 (extreme upside spike + lower close rejection): M2 detects strong rejection
    r71 = by_idx[71]
    assert r71.features["m2_excursion_dir"] == 1.0
    assert (r71.features["m2_abs_excursion_atr"] or 0.0) > 2.0
    assert (r71.features["m2_rejection_ratio"] or 0.0) > 0.65

    # On bar 72 (missing premium): premium fails closed, spot basis survives
    r72 = by_idx[72]
    assert r72.features["m3_premium_twap_4h_bps"] is None
    assert r72.features["m3_basis_twap_4h_bps"] is not None

    # Across ALL rows, unsupported microstructure fields MUST remain strictly None/missing=True
    for r in rows:
        for u_field in M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS:
            assert r.features[u_field] is None
            assert r.missing_flags[u_field] is True


def test_holdout_cutoff_rejected_and_feature_cache_roundtrip(tmp_path: Path):
    """Holdout timestamps fail closed; feature cache round-trips losslessly."""
    with pytest.raises(LookaheadError):
        FundingObservation(DEV_CUTOFF_MS, DEV_CUTOFF_MS, 0.0001, 8)

    bad_bar = ObservedBar(
        instrument="ETHUSDT",
        source="perp",
        open_ms=DEV_CUTOFF_MS - MS_5M,
        close_ms=DEV_CUTOFF_MS,
        available_ms=DEV_CUTOFF_MS,
        open=Decimal("2000.00"),
        high=Decimal("2005.00"),
        low=Decimal("1995.00"),
        close=Decimal("2002.00"),
    )
    with pytest.raises(LookaheadError):
        extract_mech_features_from_slots("ETHUSDT", [StreamSlot5m(perp=bad_bar)])

    slots, _ = _make_synthetic_slots("ETHUSDT", n_4h_bars=26)
    rows = extract_mech_features_from_slots(
        "ETHUSDT", slots, eval_start_ms=DEV_START_MS + 22 * MS_4H
    )
    cache_p = tmp_path / "features_ETHUSDT_4h.json.gz"
    meta = {"asset": "ETHUSDT", "count": len(rows)}
    save_feature_cache(cache_p, rows, meta)
    loaded_rows, loaded_meta = load_feature_cache(cache_p)
    assert loaded_meta == meta
    assert loaded_rows == rows
