"""Explicit MarketRuleSchedule (APPROXIMATE_SCENARIO), SymbolMarginSchedule (UNVERIFIED), and VenueStatusRegistry."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from ...step4.dev_loader import DEV_CUTOFF_MS, WARMUP_START_MS
from ...step4.lanes.common import (
    MarginTierSpec,
    MarketFilterRule,
    MarketRuleSchedule,
    SymbolMarginSchedule,
)
from ...step4.universe import DEV_24_SYMBOLS, VenueStatusRegistry
from ..data import sha256_json

# Explicit approximate scenario filter parameters reflecting modern Binance USD-M Perp limits.
# Exact historical exchangeInfo filter change notices are NOT present in the offline archive,
# so every rule is transparently stamped precision_status="APPROXIMATE_SCENARIO".
# Any capital claim at $500/$1,000 requires live/archived exchangeInfo verification for finalist symbols.
APPROX_FILTER_SPECS: dict[str, tuple[str, str, str, str, str]] = {
    # symbol: (step_size, tick_size, min_qty, max_qty, min_notional)
    "BTCUSDT": ("0.001", "0.10", "0.001", "1000", "100"),
    "ETHUSDT": ("0.001", "0.01", "0.001", "10000", "20"),
    "SOLUSDT": ("0.01", "0.01", "0.01", "100000", "5"),
    "BNBUSDT": ("0.01", "0.01", "0.01", "100000", "5"),
    "LINKUSDT": ("0.01", "0.001", "0.01", "100000", "5"),
    "AAVEUSDT": ("0.1", "0.01", "0.1", "100000", "5"),
    "ADAUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "APTUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "ARBUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "ATOMUSDT": ("0.01", "0.001", "0.01", "1000000", "5"),
    "AVAXUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "BCHUSDT": ("0.001", "0.01", "0.001", "100000", "5"),
    "DOGEUSDT": ("1", "0.00001", "1", "100000000", "5"),
    "DOTUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "ETCUSDT": ("0.01", "0.001", "0.01", "1000000", "5"),
    "FILUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "FTMUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "LTCUSDT": ("0.001", "0.01", "0.001", "100000", "5"),
    "MATICUSDT": ("1", "0.0001", "1", "10000000", "5"),
    "NEARUSDT": ("1", "0.001", "1", "10000000", "5"),
    "OPUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "SUIUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
    "UNIUSDT": ("0.1", "0.001", "0.1", "1000000", "5"),
    "XRPUSDT": ("0.1", "0.0001", "0.1", "10000000", "5"),
}


def build_approximate_market_rules(
    symbols: Sequence[str] = DEV_24_SYMBOLS,
) -> MarketRuleSchedule:
    """Build explicit APPROXIMATE_SCENARIO MarketRuleSchedule (no silent generic fallback)."""
    rules: list[MarketFilterRule] = []
    for sym in sorted(set(symbols)):
        step_s, tick_s, minq_s, maxq_s, minn_s = APPROX_FILTER_SPECS[sym]
        spec_payload = {
            "symbol": sym,
            "step_size": step_s,
            "tick_size": tick_s,
            "min_qty": minq_s,
            "max_qty": maxq_s,
            "min_notional": minn_s,
            "status": "APPROXIMATE_SCENARIO",
            "effective_start_ms": WARMUP_START_MS,
            "effective_end_ms": DEV_CUTOFF_MS,
        }
        rules.append(
            MarketFilterRule(
                symbol=sym,
                step_size=Decimal(step_s),
                tick_size=Decimal(tick_s),
                min_qty=Decimal(minq_s),
                max_qty=Decimal(maxq_s),
                min_notional=Decimal(minn_s),
                effective_start_ms=WARMUP_START_MS,
                effective_end_ms=DEV_CUTOFF_MS,
                published_ms=WARMUP_START_MS,
                rule_source="binance_usdm_approximate_modern_scenario_v1_unverified_historical_notices",
                rule_hash=sha256_json(spec_payload),
                precision_status="APPROXIMATE_SCENARIO",
                contract_multiplier=Decimal("1"),
                price_ref_convention="asof_known_close",
                dust_policy="close_residual_to_zero",
                reduce_only_bypasses_min_notional=True,
            )
        )
    return MarketRuleSchedule(rules)


def build_scenario_margin_schedules(
    symbols: Sequence[str] = DEV_24_SYMBOLS,
) -> dict[str, SymbolMarginSchedule]:
    """Build honest UNVERIFIED conservative scenario margin schedules (IM=20%, MM=5% up to $50k).

    Per PACK-2 Final QA (RULES: BLOCKED), exact historical per-symbol Binance USD-M leverage-bracket
    tables are NOT present in the offline archive, so dominance over historical venue tiers cannot
    be certified. Stamping provenance_status="UNVERIFIED" ensures the unmodified R2 engine runs the
    full 5m simultaneous adverse-mark check while transparently emitting SAFETY_UNVERIFIED
    (diagnostic only; replay_valid=True, certification_valid=False, personal capital BLOCKED).
    """
    tiers = (
        MarginTierSpec(
            max_notional_usdt=50_000.0,
            init_margin_rate=0.20,
            maint_margin_rate=0.05,
            maint_amount_usdt=0.0,
        ),
        MarginTierSpec(
            max_notional_usdt=250_000.0,
            init_margin_rate=0.25,
            maint_margin_rate=0.10,
            maint_amount_usdt=0.0,
        ),
        MarginTierSpec(
            max_notional_usdt=10_000_000.0,
            init_margin_rate=0.50,
            maint_margin_rate=0.20,
            maint_amount_usdt=0.0,
        ),
    )
    out: dict[str, SymbolMarginSchedule] = {}
    for sym in sorted(set(symbols)):
        src_payload = {
            "symbol": sym,
            "source_id": "step42_r1_unverified_scenario_margin_im20_mm05_v1",
            "provenance_status": "UNVERIFIED",
            "tiers": [
                (t.max_notional_usdt, t.init_margin_rate, t.maint_margin_rate) for t in tiers
            ],
            "effective_start_ms": WARMUP_START_MS,
            "effective_end_ms": DEV_CUTOFF_MS,
        }
        out[sym] = SymbolMarginSchedule(
            symbol=sym,
            tiers=tiers,
            provenance_status="UNVERIFIED",
            source_id="step42_r1_unverified_scenario_margin_im20_mm05_v1",
            source_hash=sha256_json(src_payload),
            effective_start_ms=WARMUP_START_MS,
            effective_end_ms=DEV_CUTOFF_MS,
        )
    return out


def build_default_venue_registry() -> VenueStatusRegistry:
    """Return canonical VenueStatusRegistry (hard FTM/MATIC ceilings enforced automatically)."""
    return VenueStatusRegistry(events=(), settlements=(), default_status="ACTIVE")


__all__ = [
    "APPROX_FILTER_SPECS",
    "build_approximate_market_rules",
    "build_default_venue_registry",
    "build_scenario_margin_schedules",
]
