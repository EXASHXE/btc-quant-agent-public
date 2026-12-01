"""Pre-registered Track B strategy specs (TB-01..TB-06, RN-05..RN-08) and selection helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import D, decimal
from quant_research.baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from quant_research.interfaces import ComposedStrategy, StrategySpec

from .entry import SlowSwing1hTrigger
from .exit import SlowSwingMultiDayExit
from .factors import FundingCrowdingVeto, SlowSwing4hStructure, VolRegime4hGate
from .primitives import TRACK_B_WARMUP_BARS
from .regime import SlowSwing1dRegime

TRACK_B_VERSION = "1"


def build_track_b_strategy(
    trial_id: str,
    name: str,
    *,
    max_hold_hours: int = 96,
    stop_atr_mult: Decimal = D("0.50"),
    trail_atr_mult: Decimal = D("2.00"),
    include_confirmed_pivot: bool = False,
    funding_veto_enabled: bool = False,
    vol_gate_enabled: bool = False,
    promotable: bool = True,
    parent_trial_id: str | None = None,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
) -> ComposedStrategy:
    """Instantiate a versioned, stateless Track B ComposedStrategy."""
    stop_atr_mult = decimal(stop_atr_mult)
    trail_atr_mult = decimal(trail_atr_mult)
    regime_mod = SlowSwing1dRegime()
    factor_mods: list = [
        SlowSwing4hStructure(stop_atr_mult=stop_atr_mult, tick=instrument.tick)
    ]
    if funding_veto_enabled:
        factor_mods.append(FundingCrowdingVeto())
    if vol_gate_enabled:
        factor_mods.append(VolRegime4hGate())
    entry_mod = SlowSwing1hTrigger(max_hold_hours=max_hold_hours, tick=instrument.tick)
    exit_mod = SlowSwingMultiDayExit(
        max_hold_hours=max_hold_hours,
        stop_atr_mult=stop_atr_mult,
        trail_atr_mult=trail_atr_mult,
        include_confirmed_pivot=include_confirmed_pivot,
        tick=instrument.tick,
    )
    parameters = {
        "track": "TRACK_B",
        "trial_id": trial_id,
        "trial_name": name,
        "promotable": promotable,
        "non_promotable_tag": None if promotable else "NON_PROMOTABLE",
        "parent_trial_id": parent_trial_id,
        "max_hold_hours": max_hold_hours,
        "stop_atr_mult": stop_atr_mult,
        "trail_atr_mult": trail_atr_mult,
        "include_confirmed_pivot": include_confirmed_pivot,
        "pivot_buffer_atr": D("0.25"),
        "tp1_r": D("1.50"),
        "tp1_frac": D("0.50"),
        "tp2_r": D("3.00"),
        "tp2_frac": D("0.30"),
        "runner_frac": D("0.20"),
        "funding_veto_enabled": funding_veto_enabled,
        "vol_gate_enabled": vol_gate_enabled,
        "instrument": instrument,
        "warmup_bars": dict(TRACK_B_WARMUP_BARS),
    }
    spec = StrategySpec(
        strategy_id=f"TRACK_B_{trial_id}_{name}",
        version=TRACK_B_VERSION,
        regime=regime_mod.module_id,
        factors=tuple(mod.module_id for mod in factor_mods),
        entry=entry_mod.module_id,
        exit=exit_mod.module_id,
        parameters=parameters,
        warmup_bars=TRACK_B_WARMUP_BARS,
    )
    return ComposedStrategy(spec, regime_mod, tuple(factor_mods), entry_mod, exit_mod)


def tb01_core_96h(*, instrument: InstrumentModel = DEFAULT_INSTRUMENT) -> ComposedStrategy:
    """TB-01: Slow Multi-Day Swing core 96h specification."""
    return build_track_b_strategy(
        "TB-01",
        "SLOW_SWING_CORE_96H",
        max_hold_hours=96,
        instrument=instrument,
    )


def tb02_horizon_72h(*, instrument: InstrumentModel = DEFAULT_INSTRUMENT) -> ComposedStrategy:
    """TB-02: 72h horizon ablation."""
    return build_track_b_strategy(
        "TB-02",
        "SLOW_SWING_HORIZON_72H",
        max_hold_hours=72,
        parent_trial_id="TB-01",
        instrument=instrument,
    )


def tb03_horizon_120h(*, instrument: InstrumentModel = DEFAULT_INSTRUMENT) -> ComposedStrategy:
    """TB-03: 120h horizon ablation."""
    return build_track_b_strategy(
        "TB-03",
        "SLOW_SWING_HORIZON_120H",
        max_hold_hours=120,
        parent_trial_id="TB-01",
        instrument=instrument,
    )


def tb04_structural_trail(
    *,
    max_hold_hours: int = 96,
    parent_trial_id: str = "TB-01",
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
) -> ComposedStrategy:
    """TB-04: Structural 4H pivot ratchet + ATR Chandelier runner exit."""
    return build_track_b_strategy(
        "TB-04",
        "SLOW_SWING_EXIT_STRUCTURAL_TRAIL",
        max_hold_hours=max_hold_hours,
        include_confirmed_pivot=True,
        parent_trial_id=parent_trial_id,
        instrument=instrument,
    )


def tb05_funding_veto(
    *,
    max_hold_hours: int = 96,
    include_confirmed_pivot: bool = False,
    parent_trial_id: str = "TB-01",
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
) -> ComposedStrategy:
    """TB-05: Add FUNDING_CROWDING_VETO_V1 onto best Track B exit."""
    return build_track_b_strategy(
        "TB-05",
        "SLOW_SWING_FUNDING_VETO",
        max_hold_hours=max_hold_hours,
        include_confirmed_pivot=include_confirmed_pivot,
        funding_veto_enabled=True,
        parent_trial_id=parent_trial_id,
        instrument=instrument,
    )


def tb06_vol_gate(
    *,
    max_hold_hours: int = 96,
    include_confirmed_pivot: bool = False,
    funding_veto_enabled: bool = False,
    parent_trial_id: str = "TB-01",
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
) -> ComposedStrategy:
    """TB-06: Add VOL_REGIME_4H_GATE_V1 ([0.80, 2.25]) onto best exit or TB-05."""
    return build_track_b_strategy(
        "TB-06",
        "SLOW_SWING_VOL_GATE",
        max_hold_hours=max_hold_hours,
        include_confirmed_pivot=include_confirmed_pivot,
        funding_veto_enabled=funding_veto_enabled,
        vol_gate_enabled=True,
        parent_trial_id=parent_trial_id,
        instrument=instrument,
    )


def _neighbor_from_finalist(
    trial_id: str,
    name: str,
    finalist: StrategySpec,
    *,
    stop_atr_mult: Decimal | None = None,
    trail_atr_mult: Decimal | None = None,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
) -> ComposedStrategy:
    params = finalist.parameters
    return build_track_b_strategy(
        trial_id,
        name,
        max_hold_hours=int(params["max_hold_hours"]),
        stop_atr_mult=stop_atr_mult if stop_atr_mult is not None else params["stop_atr_mult"],
        trail_atr_mult=trail_atr_mult if trail_atr_mult is not None else params["trail_atr_mult"],
        include_confirmed_pivot=bool(params["include_confirmed_pivot"]),
        funding_veto_enabled=bool(params["funding_veto_enabled"]),
        vol_gate_enabled=bool(params["vol_gate_enabled"]),
        promotable=False,
        parent_trial_id=str(params["trial_id"]),
        instrument=instrument,
    )


def rn05_stop_atr_040(
    finalist: StrategySpec, *, instrument: InstrumentModel = DEFAULT_INSTRUMENT
) -> ComposedStrategy:
    """RN-05 (NON_PROMOTABLE): stop_atr_mult = 0.40."""
    return _neighbor_from_finalist(
        "RN-05", "STOP_ATR_040", finalist, stop_atr_mult=D("0.40"), instrument=instrument
    )


def rn06_stop_atr_060(
    finalist: StrategySpec, *, instrument: InstrumentModel = DEFAULT_INSTRUMENT
) -> ComposedStrategy:
    """RN-06 (NON_PROMOTABLE): stop_atr_mult = 0.60."""
    return _neighbor_from_finalist(
        "RN-06", "STOP_ATR_060", finalist, stop_atr_mult=D("0.60"), instrument=instrument
    )


def rn07_trail_atr_170(
    finalist: StrategySpec, *, instrument: InstrumentModel = DEFAULT_INSTRUMENT
) -> ComposedStrategy:
    """RN-07 (NON_PROMOTABLE): trail_atr_mult = 1.70."""
    return _neighbor_from_finalist(
        "RN-07", "TRAIL_ATR_170", finalist, trail_atr_mult=D("1.70"), instrument=instrument
    )


def rn08_trail_atr_230(
    finalist: StrategySpec, *, instrument: InstrumentModel = DEFAULT_INSTRUMENT
) -> ComposedStrategy:
    """RN-08 (NON_PROMOTABLE): trail_atr_mult = 2.30."""
    return _neighbor_from_finalist(
        "RN-08", "TRAIL_ATR_230", finalist, trail_atr_mult=D("2.30"), instrument=instrument
    )


def build_robustness_neighbors(
    finalist: StrategySpec, *, instrument: InstrumentModel = DEFAULT_INSTRUMENT
) -> tuple[ComposedStrategy, ...]:
    """Build all 4 pre-registered NON_PROMOTABLE Gate 6 neighbors for a Track B finalist."""
    return (
        rn05_stop_atr_040(finalist, instrument=instrument),
        rn06_stop_atr_060(finalist, instrument=instrument),
        rn07_trail_atr_170(finalist, instrument=instrument),
        rn08_trail_atr_230(finalist, instrument=instrument),
    )


@dataclass(frozen=True, slots=True)
class TrackBTrialOutcome:
    """Summary metrics used for deterministic P3-F06 Track B conditional progression."""

    trial_id: str
    spec: StrategySpec
    trade_count: int
    net_expectancy_r: Decimal | None
    max_drawdown_r: Decimal | None = None


def select_best_horizon(
    outcomes: Sequence[TrackBTrialOutcome], *, min_trades: int = 30
) -> TrackBTrialOutcome | None:
    """Select best non-degenerate horizon trial among TB-01..TB-03 (else None)."""
    eligible = [
        row
        for row in outcomes
        if row.trial_id in {"TB-01", "TB-02", "TB-03"}
        and row.trade_count >= min_trades
        and row.net_expectancy_r is not None
    ]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda row: (
            row.net_expectancy_r,
            -(row.max_drawdown_r if row.max_drawdown_r is not None else D("999999")),
            -{"TB-01": 0, "TB-02": 1, "TB-03": 2}[row.trial_id],
        ),
    )


def select_tb04(
    horizon_outcomes: Sequence[TrackBTrialOutcome],
    *,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    min_trades: int = 30,
) -> ComposedStrategy | None:
    """Instantiate TB-04 from best of TB-01..03 only if N_wf >= min_trades."""
    best = select_best_horizon(horizon_outcomes, min_trades=min_trades)
    if best is None:
        return None
    return tb04_structural_trail(
        max_hold_hours=int(best.spec.parameters["max_hold_hours"]),
        parent_trial_id=best.trial_id,
        instrument=instrument,
    )


def select_best_exit(
    exit_outcomes: Sequence[TrackBTrialOutcome], *, min_trades: int = 30
) -> TrackBTrialOutcome | None:
    """Select best exit baseline among TB-01..TB-04."""
    order = {"TB-01": 0, "TB-02": 1, "TB-03": 2, "TB-04": 3}
    eligible = [
        row
        for row in exit_outcomes
        if row.trial_id in order
        and row.trade_count >= min_trades
        and row.net_expectancy_r is not None
    ]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda row: (
            row.net_expectancy_r,
            -(row.max_drawdown_r if row.max_drawdown_r is not None else D("999999")),
            -order[row.trial_id],
        ),
    )


def select_tb05(
    exit_outcomes: Sequence[TrackBTrialOutcome],
    *,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    min_trades: int = 30,
) -> ComposedStrategy | None:
    """Instantiate TB-05 onto best exit in {TB-01..TB-04} when N_wf >= min_trades."""
    best_exit = select_best_exit(exit_outcomes, min_trades=min_trades)
    if best_exit is None:
        return None
    params = best_exit.spec.parameters
    return tb05_funding_veto(
        max_hold_hours=int(params["max_hold_hours"]),
        include_confirmed_pivot=bool(params["include_confirmed_pivot"]),
        parent_trial_id=best_exit.trial_id,
        instrument=instrument,
    )


def select_tb06(
    exit_outcomes: Sequence[TrackBTrialOutcome],
    tb05_outcome: TrackBTrialOutcome | None = None,
    *,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    min_trades: int = 30,
) -> ComposedStrategy | None:
    """Instantiate TB-06 stacking TB-05 only if TB-05 beat its exit baseline on E_wf."""
    best_exit = select_best_exit(exit_outcomes, min_trades=min_trades)
    if best_exit is None:
        return None
    stack_tb05 = (
        tb05_outcome is not None
        and tb05_outcome.trade_count >= min_trades
        and tb05_outcome.net_expectancy_r is not None
        and best_exit.net_expectancy_r is not None
        and tb05_outcome.net_expectancy_r > best_exit.net_expectancy_r
    )
    anchor = tb05_outcome if stack_tb05 else best_exit
    params = anchor.spec.parameters
    return tb06_vol_gate(
        max_hold_hours=int(params["max_hold_hours"]),
        include_confirmed_pivot=bool(params["include_confirmed_pivot"]),
        funding_veto_enabled=stack_tb05,
        parent_trial_id=anchor.trial_id,
        instrument=instrument,
    )
