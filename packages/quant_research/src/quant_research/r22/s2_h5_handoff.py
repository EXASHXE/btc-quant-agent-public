"""R22 S2-H5-A synthetic fixtures, verification bundle, and H5-B ablation handoff contract.

Strictly synthetic / offline design artifacts only:
  - ZERO empirical DEV outcome reads, ZERO real fitting, ZERO Holdout access.
  - ZERO claims of positive Alpha or strategy efficacy.
  - Provides the exact shared invented H12-v1 state, invented historical lookback
    fixtures, and the exact proposed H5-B same-origin ablation & native-learner
    challenge specification for post-H3 evaluation.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from .s2_h5_contracts import (
    DEV_CUTOFF_MS,
    G_SOURCE_PIN_BRANCH,
    G_SOURCE_PIN_COMMIT,
    H5_BASE_COMMIT,
    H5_CONTRACT_VERSION,
    H5_FEATURE_NAMES,
    H5_GT_FEATURE_NAMES,
    H5_GV_FEATURE_NAMES,
    H12_ROW_CONTRACT_VERSION,
    MS_5M,
    H5FeatureConfig,
    ObservedBar,
    manifest_as_dict,
)
from .s2_h5_features import compute_h5_features_for_row, join_h5_features_to_row

# ---------------------------------------------------------------------------
# Shared invented H12-v1 row & synthetic partial-fill outcome variants
# ---------------------------------------------------------------------------

SHARED_INVENTED_H12_ROW: Mapping[str, Any] = MappingProxyType(
    {
        "asset": "ETHUSDT",
        "mechanism_id": "SYNTH_ETH_RECOVERY",
        "episode_id": "E1",
        "episode_group": "G1",
        "origin_ms": 1_000_000,
        "decision_ms": 1_300_000,
        "feature_available_ms": 1_300_000,
        "features": MappingProxyType(
            {
                "spot_acceptance": 0.5,
                "perp_recovery": 1.0,
                "volatility": 0.02,
            }
        ),
        "missing_flags": MappingProxyType(
            {
                "spot_acceptance": False,
                "perp_recovery": False,
                "volatility": False,
            }
        ),
    }
)

SHARED_INVENTED_PARTIAL_FILL_OUTCOME: Mapping[str, Any] = MappingProxyType(
    {
        "plan_id": "IMMEDIATE_12H",
        "scenario_id": "BASE_PROXY_1S_PROTECTIVE_FIRST",
        "status": "PARTIAL_FILL_CANCELLED_RESIDUAL",
        "planned_qty": "2",
        "filled_qty": "0.75",
        "cancelled_qty": "1.25",
        "residual_protection_qty": "0.75",
    }
)

SHARED_INVENTED_UNFILLED_OUTCOME: Mapping[str, Any] = MappingProxyType(
    {
        "plan_id": "IMMEDIATE_12H",
        "scenario_id": "BASE_PROXY_1S_PROTECTIVE_FIRST",
        "status": "UNFILLED_EXPIRED",
        "planned_qty": "2",
        "filled_qty": "0",
        "cancelled_qty": "2",
        "residual_protection_qty": "0",
    }
)


def make_shared_invented_row(*, extra_fields: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a mutable copy of the canonical shared invented H12-v1 row for testing."""
    row: dict[str, Any] = {
        "asset": SHARED_INVENTED_H12_ROW["asset"],
        "mechanism_id": SHARED_INVENTED_H12_ROW["mechanism_id"],
        "episode_id": SHARED_INVENTED_H12_ROW["episode_id"],
        "episode_group": SHARED_INVENTED_H12_ROW["episode_group"],
        "origin_ms": SHARED_INVENTED_H12_ROW["origin_ms"],
        "decision_ms": SHARED_INVENTED_H12_ROW["decision_ms"],
        "feature_available_ms": SHARED_INVENTED_H12_ROW["feature_available_ms"],
        "features": dict(SHARED_INVENTED_H12_ROW["features"]),
        "missing_flags": dict(SHARED_INVENTED_H12_ROW["missing_flags"]),
    }
    if extra_fields:
        for k, v in extra_fields.items():
            row[k] = copy.deepcopy(v)
    return row


def build_shared_row_lookback_bars(
    *,
    include_spot: bool = True,
    include_delayed_future_bars: bool = True,
) -> list[ObservedBar]:
    """Invented 5m lookback fixture aligned to ``SHARED_INVENTED_H12_ROW`` (``decision_ms=1300000``).

    Constructs:
      - Three contiguous completed 5m bars ``[0, 300000]``, ``[300000, 600000]``,
        ``[600000, 900000]`` forming one completed canonical 15m bar ``[0, 900000]``.
      - One completed 5m bar ``[900000, 1200000]`` inside the still-forming 15m bucket
        ``[900000, 1800000]`` (must NOT leak into 15m features).
      - Optional delayed/future bars (``available_ms > 1300000`` or ``close_ms > 1300000``)
        to verify strict causal cutoff and prefix invariance.
    """
    bars: list[ObservedBar] = []
    specs = [
        # (open_ms, close_ms, avail_ms, p_o, p_h, p_l, p_c, s_o, s_h, s_l, s_c)
        (
            0,
            300_000,
            300_000,
            "2000.00",
            "2006.00",
            "1998.00",
            "2004.00",
            "2000.00",
            "2005.50",
            "1998.00",
            "2003.50",
        ),
        (
            300_000,
            600_000,
            600_000,
            "2004.00",
            "2010.00",
            "2002.00",
            "2008.00",
            "2003.50",
            "2009.00",
            "2001.50",
            "2007.00",
        ),
        (
            600_000,
            900_000,
            900_000,
            "2008.00",
            "2014.00",
            "2006.00",
            "2012.00",
            "2007.00",
            "2012.50",
            "2005.50",
            "2010.00",
        ),
        # Completed 5m bar inside forming 15m [900_000, 1_800_000)
        (
            900_000,
            1_200_000,
            1_200_000,
            "2012.00",
            "2050.00",
            "1950.00",
            "2040.00",
            "2010.00",
            "2045.00",
            "1955.00",
            "2035.00",
        ),
    ]
    for open_ms, close_ms, avail_ms, po, ph, pl, pc, so, sh, sl, sc in specs:
        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=open_ms,
                close_ms=close_ms,
                available_ms=avail_ms,
                open=Decimal(po),
                high=Decimal(ph),
                low=Decimal(pl),
                close=Decimal(pc),
                volume=Decimal("120"),
                quote_volume=Decimal("240000"),
                trade_count=150,
                provenance="SYNTH_H5A_SHARED_FIXTURE",
            )
        )
        if include_spot:
            bars.append(
                ObservedBar(
                    instrument="ETHUSDT",
                    source="spot",
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=avail_ms,
                    open=Decimal(so),
                    high=Decimal(sh),
                    low=Decimal(sl),
                    close=Decimal(sc),
                    volume=Decimal("100"),
                    quote_volume=Decimal("200000"),
                    trade_count=120,
                    provenance="SYNTH_H5A_SHARED_FIXTURE",
                )
            )

    if include_delayed_future_bars:
        # Future bar (close_ms > decision_ms)
        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=1_200_000,
                close_ms=1_500_000,
                available_ms=1_500_000,
                open=Decimal("2040.00"),
                high=Decimal("2500.00"),
                low=Decimal("1800.00"),
                close=Decimal("2400.00"),
                volume=Decimal("999"),
                quote_volume=Decimal("2400000"),
                trade_count=999,
                provenance="SYNTH_H5A_FUTURE_BAR",
            )
        )
        # Delayed arrival completing at 1_800_000 > decision_ms
        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=1_500_000,
                close_ms=1_800_000,
                available_ms=1_850_000,
                open=Decimal("2400.00"),
                high=Decimal("2600.00"),
                low=Decimal("2300.00"),
                close=Decimal("2550.00"),
                volume=Decimal("500"),
                quote_volume=Decimal("1250000"),
                trade_count=500,
                provenance="SYNTH_H5A_DELAYED_FUTURE_BAR",
            )
        )
    return bars


SYNTH_FULL_WARMUP_T0_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z (aligned to 4h/1h/15m/5m)


def build_full_warmup_eth_fixture(
    *,
    num_4h_bars: int = 25,
    mode: str = "TREND_PAUSE",
    include_spot: bool = True,
    spot_missing_last_n_5m: int = 0,
    extra_future_5m_bars: int = 0,
) -> tuple[list[ObservedBar], int]:
    """Generate a deterministic invented ETHUSDT 5m history warming up all 17 canonical features.

    With ``num_4h_bars=25`` (100 hours = 1,200 5m bars = 400 15m bars = 100 1h bars = 25 4h bars),
    every canonical G-T and G-V feature warms up cleanly (>= 23 4h bars, >= 79 1h bars, >= 20 15m bars).
    Returns ``(bars, decision_ms)`` where ``decision_ms`` equals the exact close of the last
    pre-decision 5m bar (aligned to a 4h boundary).
    """
    if num_4h_bars < 24:
        raise ValueError("num_4h_bars must be >= 24 to warm up all canonical 4h and 1h features")
    n_5m = num_4h_bars * 48
    bars: list[ObservedBar] = []
    price = Decimal("2000.00")

    for idx in range(n_5m + extra_future_5m_bars):
        open_ms = SYNTH_FULL_WARMUP_T0_MS + idx * MS_5M
        close_ms = open_ms + MS_5M

        if mode == "TREND_PAUSE":
            if idx < n_5m - 48:
                # Persistent uptrend with gentle alternation so realized vol & ATR are well-defined.
                step = Decimal("0.55") if idx % 3 != 0 else Decimal("-0.15")
                spread_hi = Decimal("1.80")
                spread_lo = Decimal("1.40")
                qvol = Decimal("420000")
                trades = 210
                spot_offset = Decimal("-1.40")
            elif idx < n_5m - 12:
                # 12 x 15m (= 36 x 5m) impulse push higher with higher turnover and basis.
                step = Decimal("1.80") if idx % 4 != 0 else Decimal("-0.30")
                spread_hi = Decimal("3.20")
                spread_lo = Decimal("1.60")
                qvol = Decimal("750000")
                trades = 250
                spot_offset = Decimal("-2.20")
            elif idx < n_5m:
                # 4 x 15m (= 12 x 5m) decongested pause: tighter range, cooled turnover, cooled basis.
                step = Decimal("0.20") if idx % 2 == 0 else Decimal("-0.25")
                spread_hi = Decimal("0.60")
                spread_lo = Decimal("0.55")
                qvol = Decimal("190000")
                trades = 190
                spot_offset = Decimal("-0.30")
            else:
                # Future perturbation tail after decision_ms.
                step = Decimal("-18.00")
                spread_hi = Decimal("25.00")
                spread_lo = Decimal("30.00")
                qvol = Decimal("3500000")
                trades = 900
                spot_offset = Decimal("12.00")
        elif mode == "COMPRESSION_SQUEEZE":
            if idx < n_5m - 120:
                # Active oscillating baseline (90h) establishing elevated rv_long and BB width distribution.
                wave = Decimal("6.50") if (idx // 6) % 2 == 0 else Decimal("-6.20")
                step = wave / Decimal("6")
                spread_hi = Decimal("4.50")
                spread_lo = Decimal("4.20")
                qvol = Decimal("500000")
                trades = 250
                spot_offset = Decimal("-1.00")
            elif idx < n_5m:
                # Tight 10h coil around equilibrium (120 x 5m = 10 x 1h bars) producing sustained compression.
                step = Decimal("0.08") if idx % 2 == 0 else Decimal("-0.08")
                spread_hi = Decimal("0.35")
                spread_lo = Decimal("0.35")
                qvol = Decimal("280000")
                trades = 140
                spot_offset = Decimal("-0.20")
            else:
                step = Decimal("22.00")
                spread_hi = Decimal("35.00")
                spread_lo = Decimal("5.00")
                qvol = Decimal("4000000")
                trades = 400
                spot_offset = Decimal("-8.00")
        else:
            raise ValueError(f"Unsupported fixture mode: {mode!r}")

        o = price
        c = max(Decimal("10.00"), price + step)
        h = max(o, c) + spread_hi
        lo = max(Decimal("1.00"), min(o, c) - spread_lo)
        vol = (qvol / c).quantize(Decimal("0.001"))

        bars.append(
            ObservedBar(
                instrument="ETHUSDT",
                source="perp",
                open_ms=open_ms,
                close_ms=close_ms,
                available_ms=close_ms,
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=vol,
                quote_volume=qvol,
                trade_count=trades,
                provenance=f"SYNTH_H5A_{mode}",
            )
        )

        spot_omitted = spot_missing_last_n_5m > 0 and (n_5m - spot_missing_last_n_5m) <= idx < n_5m
        if include_spot and not spot_omitted:
            so = max(Decimal("1.00"), o + spot_offset)
            sc = max(Decimal("1.00"), c + spot_offset)
            sh = max(so, sc) + spread_hi
            slo = max(Decimal("1.00"), min(so, sc) - spread_lo)
            bars.append(
                ObservedBar(
                    instrument="ETHUSDT",
                    source="spot",
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=close_ms,
                    open=so,
                    high=sh,
                    low=slo,
                    close=sc,
                    volume=vol,
                    quote_volume=qvol,
                    trade_count=trades,
                    provenance=f"SYNTH_H5A_{mode}",
                )
            )
        price = c

    decision_ms = SYNTH_FULL_WARMUP_T0_MS + n_5m * MS_5M
    return bars, decision_ms


def build_h5b_ablation_spec() -> dict[str, Any]:
    """Proposed future H5-B same-origin ablation & native-learner challenge design.

    Strictly a planning/handoff contract (no empirical execution, no Alpha assertion).
    Executes only AFTER H3 economic diagnostics under a separate authorized DEV grant.
    """
    return {
        "spec_version": "H5-B-PROPOSED-v1",
        "authorization_state": "PROPOSED_NOT_AUTHORIZED_FOLLOWS_H3",
        "efficacy_or_alpha_claim": "NONE",
        "prerequisite": "H3 bounded ETH DEV economic comparison completed and reviewed",
        "target_asset": "ETHUSDT",
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "holdout_policy": "STRICTLY_EXCLUDED_GE_2026_05_01_UTC",
        "g_source_pin": {
            "commit": G_SOURCE_PIN_COMMIT,
            "branch": G_SOURCE_PIN_BRANCH,
            "historical_result": "NONE",
        },
        "same_origin_ablation": {
            "population_invariant": (
                "Identical H1 ETHUSDT recovery origin rows (same origin_ms, decision_ms, "
                "episode_id, episode_group), identical 5 feasible plans "
                "(FLAT, IMMEDIATE_12H, IMMEDIATE_24H, SPOT_CONFIRM_12H, SPOT_CONFIRM_24H), "
                "identical outcome labels, identical expanding chronological folds "
                "(seed 2022; OOS 2023-01-01..2026-04-30 UTC with full max-maturity purge), "
                "and identical execution/cost/latency/funding scenarios as H3."
            ),
            "feature_arms": [
                {
                    "arm_id": "H12_BASELINE",
                    "description": "H12 baseline pre-decision features only (anchor distances, normalized trend/pullback, spot acceptance, volatility, known liquidity, funding clock).",
                    "h5_features_included": [],
                },
                {
                    "arm_id": "H12_PLUS_GT",
                    "description": "H12 baseline + G-T trend persistence & decongested-pause context features (one-at-a-time block).",
                    "h5_features_included": list(H5_GT_FEATURE_NAMES),
                },
                {
                    "arm_id": "H12_PLUS_GV",
                    "description": "H12 baseline + G-V volatility compression & expansion context features (one-at-a-time block).",
                    "h5_features_included": list(H5_GV_FEATURE_NAMES),
                },
                {
                    "arm_id": "H12_PLUS_GT_GV",
                    "description": "H12 baseline + full H5-A G-T and G-V context blocks (joint incremental check).",
                    "h5_features_included": list(H5_FEATURE_NAMES),
                },
            ],
            "missingness_handling_in_h5b": (
                "Pass explicit binary missing_flags alongside training-fold-only imputed/centered "
                "continuous transforms (fit strictly inside each expanding training fold, never across OOS). "
                "Never drop an H12 origin because optional H5 features are in warmup or spot-masked."
            ),
            "comparable_account_economics": {
                "levels": [
                    "Level 1 (Forecast & Calibration): paired conditional net value error, lower-tail quantile coverage, fill-probability calibration by action.",
                    "Level 2 (Paired Decision Lift on Same Origins): action disagreement rate vs H12_BASELINE, paired net USDT/R lift on disagreed origins, skipped value, episode-group block uncertainty.",
                    "Level 3 (Continuous Executable OOS Account Replay): fresh independent continuous accounts over identical dates (2023-01-01..2026-04-30 UTC) with pending reservations, partial fills, residual protection, financing, cost breakdown, capital-days, max drawdown, recovery, tail loss, and matched-risk / activity-matched peers across BASE_PROXY vs ADVERSE_PROXY, 1s vs 300s activation, PROTECTIVE_FIRST vs FUNDING_FIRST, and intrabar extremes.",
                ],
                "decision_rule": (
                    "Retain an H5 feature block only if action disagreements improve executable OOS "
                    "account economics at comparable risk without ranking reversal under plausible "
                    "cost/latency/ordering stress. Reducing a losing baseline's loss is recorded as "
                    "attribution only, not a positive Alpha claim. Zero separate G strategy build."
                ),
            },
        },
        "native_learner_population_challenge": {
            "generator_kind": "LEARNED",
            "precondition": (
                "Deferred until H3/H5-B diagnostics justify challenging the hand-built ETH recovery "
                "origin stream AND any reused native learner path (e.g. S2-B) clears its lifecycle hold."
            ),
            "clock_and_calendar_alignment": (
                "Evaluate the native learner (emitting LONG, SHORT, or FLAT directly on an eligible "
                "causal bar clock, e.g., completed 15m or 1h ETHUSDT clock) using the same H12+H5-A "
                "causal market state and common continuous account calendar, NOT restricted to H1's "
                "hand-built recovery timestamps."
            ),
            "comparison_contract": (
                "Compare against H1/H2/H5-B policies and Cash on identical UTC calendar dates, "
                "identical execution/cost/margin/funding scenarios, shared ex-ante risk basis, "
                "preserving flat days, native opportunity coverage, turnover, displacement, and "
                "distinct episode-group uncertainty. Use shared-origin comparison only for conditional "
                "questions on overlapping timestamps."
            ),
        },
    }


def build_h5a_verification_bundle(config: H5FeatureConfig | None = None) -> dict[str, Any]:
    """Build a deterministic synthetic evidence bundle for H5-A verification and hashing."""
    cfg = config or H5FeatureConfig()
    shared_row = make_shared_invented_row()
    shared_bars = build_shared_row_lookback_bars(
        include_spot=True, include_delayed_future_bars=True
    )
    shared_h5 = compute_h5_features_for_row(shared_row, shared_bars, config=cfg)
    shared_joined = join_h5_features_to_row(
        shared_row, shared_h5, max_allowed_ms=cfg.max_allowed_ms
    )

    missing_h5 = compute_h5_features_for_row(shared_row, [], config=cfg)
    missing_joined = join_h5_features_to_row(
        shared_row, missing_h5, max_allowed_ms=cfg.max_allowed_ms
    )

    full_bars, full_decision_ms = build_full_warmup_eth_fixture(
        num_4h_bars=25, mode="TREND_PAUSE", include_spot=True, extra_future_5m_bars=6
    )
    full_row = {
        "asset": "ETHUSDT",
        "mechanism_id": "SYNTH_ETH_RECOVERY",
        "episode_id": "E_FULL_WARMUP",
        "episode_group": "G_FULL_WARMUP",
        "origin_ms": full_decision_ms - MS_5M,
        "decision_ms": full_decision_ms,
        "feature_available_ms": full_decision_ms,
        "features": dict(SHARED_INVENTED_H12_ROW["features"]),
        "missing_flags": dict(SHARED_INVENTED_H12_ROW["missing_flags"]),
    }
    full_h5 = compute_h5_features_for_row(full_row, full_bars, config=cfg)

    payload = {
        "contract_version": H5_CONTRACT_VERSION,
        "h12_row_contract_version": H12_ROW_CONTRACT_VERSION,
        "base_commit": H5_BASE_COMMIT,
        "manifest": manifest_as_dict(cfg),
        "shared_invented_row_case": {
            "input_row": shared_row,
            "h5_output": shared_h5.as_dict(),
            "joined_row": shared_joined,
        },
        "missing_source_case": {
            "input_row": shared_row,
            "h5_output": missing_h5.as_dict(),
            "joined_row": missing_joined,
        },
        "full_warmup_synthetic_case": {
            "decision_ms": full_decision_ms,
            "h5_output": full_h5.as_dict(),
        },
        "h5b_ablation_handoff": build_h5b_ablation_spec(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    payload["bundle_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload
