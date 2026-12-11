"""Closed, preregistered Track C slot and parameter definitions."""

from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial

from quant_research._common import D, ResearchError
from quant_research.baseline_b2 import DEFAULT_INSTRUMENT
from quant_research.interfaces import StrategySpec
from quant_research.track_b.factors import FundingCrowdingVeto

from .entry import SfpMicrostructureEntry, TrackCStrategy
from .exit import TrackCMicrostructureExit
from .factors import CvdAbsorptionFactor, LiquidityPoolMapFactor, RollingVolumeProfileFactor
from .primitives import TRACK_C_WARMUP_BARS, VP_VERSION, RollingVpCache
from .regime import Microstructure1d4hRegime

PRIMARY = tuple(f"TC-{i:02}" for i in range(1, 7))
STEP_UPS = tuple(f"TC-{i:02}" for i in range(7, 11))
NEIGHBORS = tuple(f"RNC-{i:02}" for i in range(1, 5))
AUDITS = ("AUC-01", "AUC-02")
TRACK_C_SLOTS = {
    **dict.fromkeys(PRIMARY + STEP_UPS, "CANDIDATE"),
    **dict.fromkeys(NEIGHBORS, "NON_PROMOTABLE"),
    **dict.fromkeys(AUDITS, "AUDIT_ONLY"),
}


@dataclass(frozen=True, slots=True)
class Parameters:
    trigger_frame: str = "1h"
    vp_window_bars: int = 2016
    regime_policy: str = "DUAL_CONTEXT"
    cvd_enabled: bool = True
    funding_veto_enabled: bool = False
    stop_atr_mult: D = Decimal("0.25")
    min_wick_ratio: D = Decimal("0.35")
    max_hold_hours: int = 72
    trail_atr_mult: D = Decimal("2.00")
    target_mode: str = "VP_STRUCTURAL_HYBRID"

    @property
    def warmup(self):
        return {
            **TRACK_C_WARMUP_BARS,
            "5m": self.vp_window_bars,
            "15m": 96 if self.trigger_frame == "15m" else 0,
        }


CORE = Parameters()
PRIMARY_PARAMETERS = dict(
    zip(
        PRIMARY,
        (
            CORE,
            replace(CORE, regime_policy="TREND_ALIGNED_ONLY"),
            replace(CORE, regime_policy="RANGE_EDGE_ONLY"),
            replace(CORE, vp_window_bars=4032),
            replace(CORE, cvd_enabled=False),
            replace(CORE, trigger_frame="15m", stop_atr_mult=D("0.35"), max_hold_hours=48),
        ),
        strict=True,
    )
)


def derive(slot, parent):
    fast = parent.trigger_frame == "15m"
    changes = {
        "TC-07": {"max_hold_hours": 24 if fast else 48},
        "TC-08": {"max_hold_hours": 72 if fast else 96},
        "TC-09": {"target_mode": "PURE_R_MULTIPLE"},
        "TC-10": {"funding_veto_enabled": True},
        "RNC-01": {"stop_atr_mult": D("0.28") if fast else D("0.20")},
        "RNC-02": {"stop_atr_mult": D("0.42") if fast else D("0.30")},
        "RNC-03": {"min_wick_ratio": D("0.28")},
        "RNC-04": {"min_wick_ratio": D("0.42")},
        "AUC-01": {"trail_atr_mult": D("1.70")},
        "AUC-02": {"trail_atr_mult": D("2.30")},
    }
    return replace(parent, **changes[slot])


def build_strategy(slot, parameters=None, *, parent=None, instrument=DEFAULT_INSTRUMENT):
    if slot not in TRACK_C_SLOTS:
        raise ResearchError("Unknown Track C slot")
    cfg = PRIMARY_PARAMETERS[slot] if parameters is None else parameters
    clock = cfg.trigger_frame
    profile = RollingVolumeProfileFactor(
        cfg.vp_window_bars,
        instrument.tick,
        RollingVpCache(12 if clock == "1h" else 3),
    )
    regime = Microstructure1d4hRegime()
    exit_module = TrackCMicrostructureExit(
        profile,
        clock,
        cfg.max_hold_hours,
        cfg.stop_atr_mult,
        cfg.trail_atr_mult,
        cfg.target_mode,
    )
    entry = SfpMicrostructureEntry(
        exit_module,
        cfg.regime_policy,
        cfg.min_wick_ratio,
        cfg.cvd_enabled,
        cfg.funding_veto_enabled,
    )
    factors = [LiquidityPoolMapFactor(clock), profile]
    if cfg.cvd_enabled:
        factors.append(CvdAbsorptionFactor(clock))
    if cfg.funding_veto_enabled:
        factors.append(FundingCrowdingVeto())
    spec = StrategySpec(
        f"TRACK_C_{slot}",
        "1",
        regime.module_id,
        tuple(f.module_id for f in factors),
        entry.module_id,
        exit_module.module_id,
        {
            "slot": slot,
            "tag": TRACK_C_SLOTS[slot],
            "parent": parent,
            "config": cfg,
            "instrument": instrument,
            "vp_algorithm": VP_VERSION,
            "4h_regime": "TRACK_B_THRESHOLDS_ON_4H_INPUTS",
            "double_sweep": "PRE_CLOSE_POSITION_VETO",
        },
        cfg.warmup,
    )
    return TrackCStrategy(spec, regime, tuple(factors), entry, exit_module)


def factories(slots):
    return {
        slot: partial(build_strategy, slot, cfg, parent=parent)
        for slot, (cfg, parent) in slots.items()
    }
