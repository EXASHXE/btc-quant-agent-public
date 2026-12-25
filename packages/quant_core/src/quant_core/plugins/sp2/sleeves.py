"""Isolated causal sleeve engines and declarative sleeve registry for SP2 (ABI-V4).

Each sleeve owns its signal/position transition logic and position state codec behind a
declarative ``SleeveHandler`` entry in ``SLEEVE_REGISTRY`` so onboarding a new Phase 3 sleeve
requires only adding a step function + one registry entry without modifying ``SP2PortfolioEngine``.

100% pure Python stdlib + quant_core internal imports ONLY.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ...strategy_contracts import require_contract, require_exact_int
from .math_primitives import EPS, dec_float, enc_float
from .presets import TA2_3M_UNIT_ID, TA2_ES_UNIT_ID

# ---------------------------------------------------------------------------
# Position State Factories & Lossless State Codecs
# ---------------------------------------------------------------------------


def empty_b1_pos() -> dict[str, Any]:
    return {"pos_dir": 0, "pos_w": 0.0, "rem": 0, "best_px": 0.0}


def empty_plugin_pos() -> dict[str, Any]:
    return {
        "pos_dir": 0,
        "pos_w": 0.0,
        "entry_px": 0.0,
        "best_px": 0.0,
        "mfe_armed": False,
        "entry_ms": 0,
        "bars_held": 0,
        "elapsed_ms": 0,
        "pending_exit": False,
    }


def serialize_b1_pos(p: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pos_dir": int(p["pos_dir"]),
        "pos_w": enc_float(p["pos_w"]),
        "rem": int(p["rem"]),
        "best_px": enc_float(p["best_px"]),
    }


def deserialize_b1_pos(rp: Mapping[str, Any], uid: str, sym: str) -> dict[str, Any]:
    pdir = require_exact_int(rp["pos_dir"], f"unit_pos[{uid}][{sym}].pos_dir")
    require_contract(pdir in (-1, 0, 1), "INVALID_POS_DIR", f"{uid}:{sym}")
    pw = dec_float(rp["pos_w"])
    bpx = dec_float(rp["best_px"])
    require_contract(math.isfinite(pw) and math.isfinite(bpx), "NON_FINITE_POS_STATE")
    return {
        "pos_dir": pdir,
        "pos_w": pw,
        "rem": require_exact_int(rp["rem"], f"unit_pos[{uid}][{sym}].rem", minimum=0),
        "best_px": bpx,
    }


def serialize_plugin_pos(p: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pos_dir": int(p["pos_dir"]),
        "pos_w": enc_float(p["pos_w"]),
        "entry_px": enc_float(p["entry_px"]),
        "best_px": enc_float(p["best_px"]),
        "mfe_armed": bool(p["mfe_armed"]),
        "entry_ms": int(p["entry_ms"]),
        "bars_held": int(p["bars_held"]),
        "elapsed_ms": int(p["elapsed_ms"]),
        "pending_exit": bool(p["pending_exit"]),
    }


def deserialize_plugin_pos(rp: Mapping[str, Any], uid: str, sym: str) -> dict[str, Any]:
    pdir = require_exact_int(rp["pos_dir"], f"unit_pos[{uid}][{sym}].pos_dir")
    require_contract(pdir in (-1, 0, 1), "INVALID_POS_DIR", f"{uid}:{sym}")
    pw = dec_float(rp["pos_w"])
    bpx = dec_float(rp["best_px"])
    epx = dec_float(rp["entry_px"])
    require_contract(
        math.isfinite(pw) and math.isfinite(bpx) and math.isfinite(epx),
        "NON_FINITE_POS_STATE",
    )
    require_contract(type(rp["mfe_armed"]) is bool, "INVALID_MFE_ARMED_BOOL")
    require_contract(type(rp["pending_exit"]) is bool, "INVALID_PENDING_EXIT_BOOL")
    return {
        "pos_dir": pdir,
        "pos_w": pw,
        "entry_px": epx,
        "best_px": bpx,
        "mfe_armed": rp["mfe_armed"],
        "entry_ms": require_exact_int(rp["entry_ms"], "entry_ms", minimum=0),
        "bars_held": require_exact_int(rp["bars_held"], "bars_held", minimum=0),
        "elapsed_ms": require_exact_int(rp["elapsed_ms"], "elapsed_ms", minimum=0),
        "pending_exit": rp["pending_exit"],
    }


# ---------------------------------------------------------------------------
# Causal Single-Bar Position Kernels (Exact Research Ports)
# ---------------------------------------------------------------------------


def step_b1_position(
    pos: dict[str, Any],
    *,
    tradable: bool,
    px: float,
    vol_7d_safe: float,
    long_trig: bool,
    short_trig: bool,
    hold_hours: int,
    short_hold_hours: int,
    per_sym_vol: float,
    max_leg_lev: float,
    atr_trail_mult: float | None,
    short_trail_mult: float | None,
    flatten_first: bool,
    long_entry_scale: float | None,
) -> float:
    """Exact single-bar port of swarm_r1.simulate_directional_with_hooks."""
    if not tradable:
        if pos["rem"] > 0:
            pos["rem"] -= 1
        return float(pos["pos_w"])

    sig = 1 if long_trig else (-1 if short_trig else 0)
    just_flattened_opposite = False

    if pos["pos_dir"] != 0:
        pos["rem"] -= 1
        d_vol = max(vol_7d_safe, 0.005)
        if pos["pos_dir"] == 1:
            pos["best_px"] = max(pos["best_px"], px)
            dd = (pos["best_px"] - px) / max(pos["best_px"], EPS)
            tr = atr_trail_mult
        else:
            pos["best_px"] = min(pos["best_px"], px)
            dd = (px - pos["best_px"]) / max(pos["best_px"], EPS)
            tr = short_trail_mult

        exit_now = pos["rem"] <= 0
        if tr is not None and dd >= tr * d_vol:
            exit_now = True
        if flatten_first and sig == -pos["pos_dir"]:
            exit_now = True
            just_flattened_opposite = True

        if exit_now:
            pos["pos_dir"] = 0
            pos["pos_w"] = 0.0
            pos["rem"] = 0

    if sig != 0 and not just_flattened_opposite and (pos["pos_dir"] == 0 or pos["pos_dir"] != sig):
        base_sz = min(max_leg_lev, per_sym_vol / max(vol_7d_safe, 0.005))
        if sig == 1 and long_entry_scale is not None:
            if long_entry_scale <= 0.0:
                return float(pos["pos_w"])
            base_sz *= long_entry_scale
        pos["pos_dir"] = sig
        pos["pos_w"] = sig * base_sz
        pos["rem"] = hold_hours if sig == 1 else short_hold_hours
        pos["best_px"] = px

    return float(pos["pos_w"])


def step_plugin_position(
    pos: dict[str, Any],
    *,
    t_ms: int,
    tradable: bool,
    px: float,
    vol_7d_safe: float,
    long_trig: bool,
    short_trig: bool,
    long_rev: bool,
    short_rev: bool,
    hold_hours: int,
    per_sym_vol: float,
    max_leg_lev: float,
    min_leg_lev: float,
    mfe_arm_vol: float | None,
    lock_trail_vol: float | None,
    base_trail_vol: float | None,
    flatten_first: bool,
    allow_same_bar_reentry: bool,
) -> float:
    """Exact single-bar port of spack1_microstructure.simulate_plugin_directional + exits.py."""
    if pos["pos_dir"] != 0:
        pos["bars_held"] += 1
        pos["elapsed_ms"] = max(pos["elapsed_ms"], t_ms - pos["entry_ms"])

    if not tradable:
        if pos["pos_dir"] != 0 and pos["bars_held"] >= hold_hours:
            pos["pending_exit"] = True
        return float(pos["pos_w"])

    sig = 1 if long_trig else (-1 if short_trig else 0)
    rev_sig = 1 if long_rev else (-1 if short_rev else 0)
    block_reentry = False

    if pos["pos_dir"] != 0:
        side = pos["pos_dir"]
        pos["best_px"] = max(pos["best_px"], px) if side == 1 else min(pos["best_px"], px)
        d_vol = max(vol_7d_safe, 0.005)

        exit_now = bool(pos["pending_exit"]) or (pos["bars_held"] >= hold_hours)
        if exit_now and not allow_same_bar_reentry:
            block_reentry = True

        # MfeRatchetStop or VolTrailStop
        if mfe_arm_vol is not None and lock_trail_vol is not None:
            if side == 1:
                best = max(pos["best_px"], px)
                mfe = max(0.0, (best - pos["entry_px"]) / max(pos["entry_px"], EPS))
                dd_best = max(0.0, (best - px) / max(best, EPS))
            else:
                best = min(pos["best_px"], px)
                mfe = max(0.0, (pos["entry_px"] - best) / max(pos["entry_px"], EPS))
                dd_best = max(0.0, (px - best) / max(best, EPS))
            armed = bool(pos["mfe_armed"]) or (mfe >= mfe_arm_vol * d_vol)
            pos["mfe_armed"] = armed
            eff_tr = (
                min(base_trail_vol, lock_trail_vol)
                if (armed and base_trail_vol is not None)
                else (lock_trail_vol if armed else base_trail_vol)
            )
            if eff_tr is not None and dd_best >= eff_tr * d_vol:
                exit_now = True
                if not allow_same_bar_reentry:
                    block_reentry = True
        elif base_trail_vol is not None:
            if side == 1:
                best = max(pos["best_px"], px)
                dd_best = max(0.0, (best - px) / max(best, EPS))
            else:
                best = min(pos["best_px"], px)
                dd_best = max(0.0, (px - best) / max(best, EPS))
            if dd_best >= base_trail_vol * d_vol:
                exit_now = True
                if not allow_same_bar_reentry:
                    block_reentry = True

        if flatten_first and rev_sig == -side:
            exit_now = True
            block_reentry = True

        if exit_now:
            pos["pos_dir"] = 0
            pos["pos_w"] = 0.0
            pos["entry_px"] = 0.0
            pos["best_px"] = 0.0
            pos["mfe_armed"] = False
            pos["entry_ms"] = 0
            pos["bars_held"] = 0
            pos["elapsed_ms"] = 0
            pos["pending_exit"] = False
            if not allow_same_bar_reentry:
                block_reentry = True

    if sig != 0 and not block_reentry and (pos["pos_dir"] == 0 or pos["pos_dir"] != sig):
        raw_sz = per_sym_vol / max(vol_7d_safe, 0.005)
        base_sz = min(max_leg_lev, max(min_leg_lev, raw_sz))
        pos["pos_dir"] = sig
        pos["pos_w"] = sig * base_sz
        pos["entry_px"] = px
        pos["best_px"] = px
        pos["mfe_armed"] = False
        pos["entry_ms"] = t_ms
        pos["bars_held"] = 0
        pos["elapsed_ms"] = 0
        pos["pending_exit"] = False

    return float(pos["pos_w"])


# ---------------------------------------------------------------------------
# Declarative Sleeve Context, Handler & Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SleeveContext:
    """Bar-level read-only context passed into every causal sleeve step function."""

    decision_ms: int
    n3_long_scale: float
    unit_sym_count: int


SleeveStepFn = Callable[[dict[str, Any], Mapping[str, Any], SleeveContext], float]


@dataclass(frozen=True, slots=True)
class SleeveHandler:
    """Declarative binding for an isolated causal sleeve engine and its position state codec."""

    unit_id: str
    position_kind: str
    step_symbol: SleeveStepFn
    new_position: Callable[[], dict[str, Any]]
    serialize_position: Callable[[Mapping[str, Any]], dict[str, Any]]
    deserialize_position: Callable[[Mapping[str, Any], str, str], dict[str, Any]]


def make_b1_sleeve_handler(unit_id: str, step_symbol: SleeveStepFn) -> SleeveHandler:
    """Build a declarative B1-family sleeve handler with canonical B1 position state codec."""
    return SleeveHandler(
        unit_id=unit_id,
        position_kind="b1",
        step_symbol=step_symbol,
        new_position=empty_b1_pos,
        serialize_position=serialize_b1_pos,
        deserialize_position=deserialize_b1_pos,
    )


def make_plugin_sleeve_handler(unit_id: str, step_symbol: SleeveStepFn) -> SleeveHandler:
    """Build a declarative plugin-family sleeve handler with canonical plugin position codec."""
    return SleeveHandler(
        unit_id=unit_id,
        position_kind="plugin",
        step_symbol=step_symbol,
        new_position=empty_plugin_pos,
        serialize_position=serialize_plugin_pos,
        deserialize_position=deserialize_plugin_pos,
    )


# ---------------------------------------------------------------------------
# The 5 Isolated Causal Sleeve Step Engines
# ---------------------------------------------------------------------------


def step_b1_sysa1_n301(
    pos: dict[str, Any],
    f: Mapping[str, Any],
    ctx: SleeveContext,
) -> float:
    quiet = (f["rv12_pmin48"] < 0.78) or (f["gk12_pmin48"] < 0.78)
    exp = (f["rv_term_12"] > 1.15) and (f["gk_term_12"] > 1.10)
    l_tr = (
        quiet
        and exp
        and (f["ret12"] > 0.0)
        and (f["er12"] >= 0.42)
        and (f["clv12"] >= 0.50)
        and f["trad"]
    )
    s_tr = (
        quiet
        and exp
        and (f["ret12"] < 0.0)
        and (f["er12"] >= 0.42)
        and (f["clv12"] <= -0.50)
        and f["trad"]
    )
    return step_b1_position(
        pos,
        tradable=f["trad"],
        px=f["close"],
        vol_7d_safe=f["vol_7d_48"],
        long_trig=l_tr,
        short_trig=s_tr,
        hold_hours=168,
        short_hold_hours=168,
        per_sym_vol=0.030 / max(ctx.unit_sym_count, 1),
        max_leg_lev=0.80,
        atr_trail_mult=None,
        short_trail_mult=None,
        flatten_first=False,
        long_entry_scale=ctx.n3_long_scale,
    )


def step_b1_s2503_veto(
    pos: dict[str, Any],
    f: Mapping[str, Any],
    ctx: SleeveContext,
) -> float:
    quiet = (f["rv12_pmin48"] <= 0.78) or (f["gk12_pmin48"] <= 0.78)
    exp = (f["rv_term_12"] >= 1.15) and (f["gk_term_12"] >= 1.10)
    l_tr = (
        quiet
        and exp
        and (f["ret12"] > 0.0)
        and (f["er12"] >= 0.42)
        and (f["clv12"] >= 0.50)
        and f["trad"]
        and (f["a2_reg"] >= 0)
    )
    s_tr = (
        quiet
        and exp
        and (f["ret12"] < 0.0)
        and (f["er12"] >= 0.42)
        and (f["clv12"] <= -0.50)
        and f["trad"]
        and (f["a2_reg"] <= 0)
        and f["prem_pass"]
    )
    return step_b1_position(
        pos,
        tradable=f["trad"],
        px=f["close"],
        vol_7d_safe=f["vol_7d_48"],
        long_trig=l_tr,
        short_trig=s_tr,
        hold_hours=168,
        short_hold_hours=168,
        per_sym_vol=0.030 / max(ctx.unit_sym_count, 1),
        max_leg_lev=0.80,
        atr_trail_mult=3.5,
        short_trail_mult=3.5,
        flatten_first=False,
        long_entry_scale=ctx.n3_long_scale,
    )


def step_b2_r2n101_mfe(
    pos: dict[str, Any],
    f: Mapping[str, Any],
    ctx: SleeveContext,
) -> float:
    liq_ok = (
        math.isfinite(f["qvol_24h"])
        and f["qvol_24h"] >= 5_000_000.0
        and math.isfinite(f["qvol"])
        and f["qvol"] >= 2_000_000.0
    )
    s_tr = (
        f["trad"]
        and liq_ok
        and math.isfinite(f["lo_prev_72"])
        and f["close"] < f["lo_prev_72"]
        and math.isfinite(f["rsj_24h"])
        and f["rsj_24h"] <= -0.25
        and math.isfinite(f["dn_rat_24h"])
        and f["dn_rat_24h"] >= 0.75
        and f["prem_pass"]
    )
    return step_plugin_position(
        pos,
        t_ms=ctx.decision_ms,
        tradable=f["trad"],
        px=f["close"],
        vol_7d_safe=f["vol_7d_48"],
        long_trig=False,
        short_trig=s_tr,
        long_rev=False,
        short_rev=s_tr,
        hold_hours=72,
        per_sym_vol=0.030 / ctx.unit_sym_count,
        max_leg_lev=0.50,
        min_leg_lev=0.0,
        mfe_arm_vol=1.5,
        lock_trail_vol=0.9,
        base_trail_vol=2.2,
        flatten_first=False,
        allow_same_bar_reentry=False,
    )


def step_b3_r2n202_es_liq(
    pos: dict[str, Any],
    f: Mapping[str, Any],
    ctx: SleeveContext,
) -> float:
    raw_trad = (
        f["trad"]
        and math.isfinite(f["qvol_pos"])
        and math.isfinite(f["am_rel"])
        and math.isfinite(f["qflow"])
        and math.isfinite(f["ret12"])
        and f["vol_7d_72_fin"]
    )
    filt_ok = f["am_rel"] <= 0.70
    l_raw = raw_trad and filt_ok and (f["qflow"] >= 0.85) and (f["ret12"] > 0.0)
    s_raw = raw_trad and filt_ok and (f["qflow"] <= -0.85) and (f["ret12"] < 0.0)
    return step_plugin_position(
        pos,
        t_ms=ctx.decision_ms,
        tradable=f["trad"],
        px=f["close"],
        vol_7d_safe=f["vol_7d_72"],
        long_trig=l_raw and f["liq_ok_b3"],
        short_trig=s_raw and f["liq_ok_b3"],
        long_rev=l_raw,
        short_rev=s_raw,
        hold_hours=48,
        per_sym_vol=0.012,
        max_leg_lev=0.45,
        min_leg_lev=0.25,
        mfe_arm_vol=None,
        lock_trail_vol=None,
        base_trail_vol=None,
        flatten_first=True,
        allow_same_bar_reentry=False,
    )


def step_b3_r2n201_reg(
    pos: dict[str, Any],
    f: Mapping[str, Any],
    ctx: SleeveContext,
) -> float:
    raw_trad = (
        f["trad"]
        and math.isfinite(f["rv_rel"])
        and math.isfinite(f["rv_burst"])
        and math.isfinite(f["p_imb"])
        and math.isfinite(f["ret12"])
        and f["vol_7d_72_fin"]
    )
    rv_ok = (f["rv_rel"] >= 1.40) and (f["rv_burst"] <= 3.50)
    l_raw = (
        raw_trad
        and rv_ok
        and (f["p_imb"] >= 0.035)
        and (f["ret12"] > 0.0)
        and (f["a2_reg"] != 0)
    )
    s_raw = (
        raw_trad
        and rv_ok
        and (f["p_imb"] <= -0.035)
        and (f["ret12"] < 0.0)
        and (f["a2_reg"] != 0)
    )
    return step_plugin_position(
        pos,
        t_ms=ctx.decision_ms,
        tradable=f["trad"],
        px=f["close"],
        vol_7d_safe=f["vol_7d_72"],
        long_trig=l_raw and f["liq_ok_b3"],
        short_trig=s_raw and f["liq_ok_b3"],
        long_rev=l_raw,
        short_rev=s_raw,
        hold_hours=42,
        per_sym_vol=0.012,
        max_leg_lev=0.45,
        min_leg_lev=0.25,
        mfe_arm_vol=None,
        lock_trail_vol=None,
        base_trail_vol=None,
        flatten_first=True,
        allow_same_bar_reentry=False,
    )


SLEEVE_REGISTRY: Mapping[str, SleeveHandler] = MappingProxyType(
    {
        "PK_B1_SYSA1_N301": make_b1_sleeve_handler("PK_B1_SYSA1_N301", step_b1_sysa1_n301),
        "PK_B1_S2503_VETO": make_b1_sleeve_handler("PK_B1_S2503_VETO", step_b1_s2503_veto),
        "SP1_B2_R2N101_MFE": make_plugin_sleeve_handler("SP1_B2_R2N101_MFE", step_b2_r2n101_mfe),
        "SP1_B3_R2N202_ES_LIQ": make_plugin_sleeve_handler(
            "SP1_B3_R2N202_ES_LIQ", step_b3_r2n202_es_liq
        ),
        TA2_ES_UNIT_ID: make_plugin_sleeve_handler(TA2_ES_UNIT_ID, step_b3_r2n201_reg),
        TA2_3M_UNIT_ID: make_plugin_sleeve_handler(TA2_3M_UNIT_ID, step_b3_r2n201_reg),
    }
)


def get_sleeve_handler(
    uid: str,
    registry: Mapping[str, SleeveHandler] = SLEEVE_REGISTRY,
) -> SleeveHandler:
    """Resolve a declarative sleeve handler by unit ID (fail closed if unregistered)."""
    require_contract(uid in registry, "UNKNOWN_SLEEVE_UNIT", uid)
    return registry[uid]


def build_sleeve_registry(
    extra: Mapping[str, SleeveHandler] | None = None,
) -> Mapping[str, SleeveHandler]:
    """Return an immutable sleeve registry extending canonical units with optional Phase 3 sleeves."""
    if not extra:
        return SLEEVE_REGISTRY
    merged = dict(SLEEVE_REGISTRY)
    for uid, handler in extra.items():
        require_contract(isinstance(handler, SleeveHandler), "INVALID_SLEEVE_HANDLER", uid)
        require_contract(handler.unit_id == uid, "SLEEVE_HANDLER_ID_MISMATCH", uid)
        merged[uid] = handler
    return MappingProxyType(merged)


__all__ = [
    "SLEEVE_REGISTRY",
    "SleeveContext",
    "SleeveHandler",
    "SleeveStepFn",
    "build_sleeve_registry",
    "deserialize_b1_pos",
    "deserialize_plugin_pos",
    "empty_b1_pos",
    "empty_plugin_pos",
    "get_sleeve_handler",
    "make_b1_sleeve_handler",
    "make_plugin_sleeve_handler",
    "serialize_b1_pos",
    "serialize_plugin_pos",
    "step_b1_position",
    "step_b1_s2503_veto",
    "step_b1_sysa1_n301",
    "step_b2_r2n101_mfe",
    "step_b3_r2n201_reg",
    "step_b3_r2n202_es_liq",
    "step_plugin_position",
]
