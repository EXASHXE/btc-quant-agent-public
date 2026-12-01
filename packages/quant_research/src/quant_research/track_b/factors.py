"""Track B causal FactorModules: 4H structure, funding crowding veto, and 4H vol gate."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import ZERO, D, decimal, exact
from quant_research.records import MarketSlice

from .primitives import (
    TRACK_B_WARMUP_BARS,
    atr14_series,
    axis,
    ema,
    funding_24h_mean,
    linear_percentile,
    pivots,
    round_grid,
    select_4h_prefix,
    validate_funding_series,
    validate_kline_series,
)

FAMILY_ORDER = ("SLOW_PULLBACK", "SLOW_CONTINUATION")


@exact
def compute_4h_stop_and_atr(
    market: MarketSlice,
    sign: int,
    *,
    stop_atr_mult: Decimal = D("0.50"),
    tick: Decimal = D("0.01"),
) -> tuple[Decimal, Decimal]:
    """Compute the 4H structural hard stop and causal ATR14(4h) for K_4h."""
    k4h, h4_prefix = select_4h_prefix(market)
    _ = k4h
    tr4 = atr14_series(h4_prefix)[-1]
    recent = h4_prefix[-4:-1]
    anchor = min(recent, key=lambda bar: axis(bar, sign)[2])
    base = axis(anchor, sign)[2]
    hard_stop = round_grid(sign * (base - stop_atr_mult * tr4), tick, up=(sign < 0))
    return hard_stop, tr4


@dataclass(frozen=True, slots=True)
class SlowSwing4hStructure:
    """Stateless 4H setup structure and geometry factor module (blue-sky safe)."""

    stop_atr_mult: Decimal = D("0.50")
    tick: Decimal = D("0.01")
    module_id: str = "SLOW_SWING_4H_STRUCTURE_V1"

    def __post_init__(self):
        object.__setattr__(self, "stop_atr_mult", decimal(self.stop_atr_mult))
        object.__setattr__(self, "tick", decimal(self.tick))

    @exact
    def evaluate(self, market: MarketSlice, regime: str) -> Mapping:
        """Identify a causal 4H pullback or continuation setup aligned with 1D regime."""
        for frame in ("1d", "4h"):
            issue = validate_kline_series(market, frame, TRACK_B_WARMUP_BARS[frame])
            if issue is not None:
                return {"status": issue[0], "frame": issue[1]}

        if regime not in {"UP", "DOWN"}:
            return {"status": "REGIME_NOT_DIRECTIONAL", "regime": regime}

        sign = 1 if regime == "UP" else -1
        direction = "LONG" if sign > 0 else "SHORT"
        k4h, h4_prefix = select_4h_prefix(market)
        tr4 = atr14_series(h4_prefix)[-1]
        if tr4 <= 0:
            return {"status": "INVALID_ATR"}
        ema20_4h = ema([bar.close for bar in h4_prefix], 20)[-1]

        recent = h4_prefix[-4:-1]
        impulse_win = h4_prefix[-12:-4]
        shelf = [axis(bar, sign) for bar in recent]
        impulse = max(axis(bar, sign)[1] for bar in impulse_win)
        ceiling = max(row[1] for row in shelf)
        anchor = min(recent, key=lambda bar: axis(bar, sign)[2])
        base = axis(anchor, sign)[2]

        opened, fav_high, adv_low, close = axis(k4h, sign)
        depth = (impulse - base) / tr4
        shelf_width = (ceiling - base) / tr4
        body_ratio = abs(k4h.close - k4h.open) / (k4h.high - k4h.low) if k4h.high > k4h.low else ZERO
        vols_10 = sorted(bar.volume for bar in h4_prefix[-11:-1])
        typical_vol = (vols_10[4] + vols_10[5]) / 2

        healthy_k4h = (
            sign * (k4h.close - ema20_4h) > 0
            and close > opened
            and close > shelf[-1][3]
            and body_ratio >= D("0.40")
            and adv_low >= base
        )
        matches: list[str] = []
        if healthy_k4h and D("0.75") <= depth <= D("3.25") and shelf[-1][2] > base:
            matches.append("SLOW_PULLBACK")
        if (
            healthy_k4h
            and D("-0.35") <= depth <= D("1.35")
            and shelf_width <= D("1.25")
            and close > ceiling + self.tick
            and (typical_vol <= 0 or k4h.volume >= typical_vol * D("0.80"))
        ):
            matches.append("SLOW_CONTINUATION")

        if not matches:
            return {"status": "NO_FAMILY_MATCH"}

        family = matches[0]
        relevant = shelf[-2:] if family == "SLOW_PULLBACK" else shelf
        line = max(fav_high, *(row[1] for row in relevant))
        confirmation_line = sign * line
        confirmation_buffer = max(self.tick, D("0.08") * tr4)
        structural_invalidation = sign * (base - D("0.20") * tr4)
        hard_stop = round_grid(sign * (base - self.stop_atr_mult * tr4), self.tick, up=(sign < 0))

        b1 = sign * (line - D("0.25") * tr4)
        b2 = sign * (line + D("0.75") * tr4)
        entry_low = round_grid(min(b1, b2), self.tick, up=True)
        entry_high = round_grid(max(b1, b2), self.tick, up=False)
        if min(hard_stop, structural_invalidation, entry_low, entry_high) <= 0 or entry_low > entry_high:
            return {"status": "INVALID_GEOMETRY"}

        stop_width = sign * (k4h.close - hard_stop)
        if not D("0.75") * tr4 <= stop_width <= D("3.00") * tr4:
            return {"status": "STOP_WIDTH_OUT_OF_BOUNDS"}

        eligible_1d = [
            pivot
            for pivot in pivots(market.bars["1d"], highs=(sign > 0), lag=2)
            if sign * pivot.price > sign * confirmation_line
        ]
        if eligible_1d:
            nearest = min(eligible_1d, key=lambda pivot: (sign * pivot.price, -pivot.confirmed_ms))
            obstacle_price = nearest.price
            obstacle_confirmed_ms = nearest.confirmed_ms
            obstacle_status = "DAILY_PIVOT_ESTABLISHED"
        else:
            obstacle_price = None
            obstacle_confirmed_ms = None
            obstacle_status = "BLUE_SKY_UNBOUNDED"

        return {
            "status": "SETUP_FOUND",
            "direction": direction,
            "sign": sign,
            "family": family,
            "matching_families": tuple(matches),
            "k4h_open_ms": k4h.open_ms,
            "k4h_close_ms": k4h.close_ms,
            "atr14_4h": tr4,
            "confirmation_line": confirmation_line,
            "confirmation_buffer": confirmation_buffer,
            "structural_invalidation": structural_invalidation,
            "hard_stop": hard_stop,
            "entry_low": entry_low,
            "entry_high": entry_high,
            "obstacle_price": obstacle_price,
            "obstacle_confirmed_ms": obstacle_confirmed_ms,
            "obstacle_status": obstacle_status,
            "stop_atr_mult": self.stop_atr_mult,
            "tick": self.tick,
        }


@dataclass(frozen=True, slots=True)
class FundingCrowdingVeto:
    """Fail-closed 30d 90th-percentile + 0.00030 floor directional funding crowding veto."""

    floor_rate: Decimal = D("0.00030")
    quantile_rank: Decimal = D("0.90")
    module_id: str = "FUNDING_CROWDING_VETO_V1"

    def __post_init__(self):
        object.__setattr__(self, "floor_rate", decimal(self.floor_rate))
        object.__setattr__(self, "quantile_rank", decimal(self.quantile_rank))

    @exact
    def evaluate(self, market: MarketSlice, regime: str) -> Mapping:
        """Veto entries into crowded directional funding regimes; fail closed on missing/gapped funding."""
        funding_issue, interval_ms = validate_funding_series(
            market.funding, market.decision_ms, TRACK_B_WARMUP_BARS["funding"]
        )
        if funding_issue is not None:
            return {"status": "FILTER_REJECTED", "passed": False, "reason": funding_issue}
        if regime not in {"UP", "DOWN"}:
            return {
                "status": "REGIME_NOT_DIRECTIONAL",
                "passed": False,
                "reason": "REGIME_NOT_DIRECTIONAL",
            }

        sign = 1 if regime == "UP" else -1
        window = market.funding[-TRACK_B_WARMUP_BARS["funding"] :]
        r_bar_24h = funding_24h_mean(window)
        q90 = linear_percentile(sorted(sign * row.rate for row in window), self.quantile_rank)
        signed_avg = sign * r_bar_24h
        if signed_avg > self.floor_rate and signed_avg >= q90:
            return {
                "status": "FILTER_REJECTED",
                "passed": False,
                "reason": "EXTREME_CROWDING_FUNDING_VETO",
                "signed_r_24h": signed_avg,
                "q90": q90,
                "cadence_ms": interval_ms,
            }
        return {
            "status": "PASS",
            "passed": True,
            "reason": None,
            "signed_r_24h": signed_avg,
            "q90": q90,
            "cadence_ms": interval_ms,
        }


@dataclass(frozen=True, slots=True)
class VolRegime4hGate:
    """Causal 4H ATR(14) compression/climactic-spike gate ([0.80, 2.25] of 60-bar median)."""

    min_ratio: Decimal = D("0.80")
    max_ratio: Decimal = D("2.25")
    median_window: int = 60
    module_id: str = "VOL_REGIME_4H_GATE_V1"

    def __post_init__(self):
        object.__setattr__(self, "min_ratio", decimal(self.min_ratio))
        object.__setattr__(self, "max_ratio", decimal(self.max_ratio))

    @exact
    def evaluate(self, market: MarketSlice, regime: str) -> Mapping:
        """Accept only non-compressed, non-climactic 4H volatility regimes."""
        _ = regime
        issue = validate_kline_series(market, "4h", TRACK_B_WARMUP_BARS["4h"])
        if issue is not None:
            return {"status": issue[0], "frame": issue[1], "passed": False, "reason": f"{issue[0]}:{issue[1]}"}

        _, h4_prefix = select_4h_prefix(market)
        atr_seq = atr14_series(h4_prefix)
        if len(atr_seq) < self.median_window:
            return {"status": "FEATURE_WARMUP", "frame": "4h", "passed": False, "reason": "FEATURE_WARMUP:4h"}
        med_60 = linear_percentile(sorted(atr_seq[-self.median_window :]), D("0.50"))
        if med_60 <= 0:
            return {
                "status": "FILTER_REJECTED",
                "passed": False,
                "reason": "VOL_REGIME_COMPRESSED",
            }
        vol_ratio = atr_seq[-1] / med_60
        if vol_ratio < self.min_ratio:
            return {
                "status": "FILTER_REJECTED",
                "passed": False,
                "reason": "VOL_REGIME_COMPRESSED",
                "vol_ratio_4h": vol_ratio,
                "med_60": med_60,
            }
        if vol_ratio > self.max_ratio:
            return {
                "status": "FILTER_REJECTED",
                "passed": False,
                "reason": "VOL_REGIME_CLIMACTIC_SPIKE",
                "vol_ratio_4h": vol_ratio,
                "med_60": med_60,
            }
        return {
            "status": "PASS",
            "passed": True,
            "reason": None,
            "vol_ratio_4h": vol_ratio,
            "med_60": med_60,
            "atr14_4h": atr_seq[-1],
        }
