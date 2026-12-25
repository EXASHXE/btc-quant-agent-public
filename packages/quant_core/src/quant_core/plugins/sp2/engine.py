"""Restart-safe incremental pure-stdlib engine for SPACK2 5-sleeve portfolios (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ...portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    REQUIRED_S2_SERIES_WAVE0,
    ExecutionProfileSpecV2,
    S2SnapshotV2,
)
from ...strategy_contracts import require_contract, require_exact_int, require_symbol
from ...strategy_v2 import ZERO, format_canonical_decimal, parse_strict_decimal
from .allocator import (
    apply_execution_profile_step,
    apply_regime_derisk_step,
    combine_sleeves_row,
    evaluate_s2_gate,
)
from .math_primitives import (
    EPS,
    SQRT_24,
    append_capped,
    dec_buf,
    dec_float,
    dec_packed_buf,
    enc_buf,
    enc_float,
    enc_packed_buf,
    win_max,
    win_mean,
    win_median,
    win_min,
    win_std,
    win_sum,
)
from .presets import (
    CANONICAL_UNIT_SPECS,
    DEFAULT_FILTER_SPECS,
    TA2_3M_UNIT_ID,
    TA2_ES_UNIT_ID,
    UNITS_3M_5SLEEVE,
)
from .sleeves import (
    SLEEVE_REGISTRY,
    SleeveContext,
    SleeveHandler,
    get_sleeve_handler,
)


@dataclass(frozen=True, slots=True)
class BarFeaturesInput:
    """Internal per-symbol 1h causal observation converted from ABI-V4 HourlyFeatureBarV2."""

    open_ms: int
    end_ms: int
    tradable: bool
    open: float
    high: float
    low: float
    close: float
    quote_volume: float
    taker_buy_vol: float
    taker_sell_vol: float
    rv_5m: float
    up_rv_5m: float
    dn_rv_5m: float
    gk_5m: float
    prem_mean: float


def _empty_symbol_buffers() -> dict[str, Any]:
    return {
        "log_c": [],
        "r1": [],
        "high": [],
        "low": [],
        "close": [],
        "ffill_close": math.nan,
        "prev_ffill_close": math.nan,
        "rv_5m": [],
        "rv_derisk": [],
        "gk_5m": [],
        "up_rv_5m": [],
        "dn_rv_5m": [],
        "prem_mean": [],
        "qvol": [],
        "qvol_pos": [],
        "amihud": [],
        "qflow_1h": [],
        "tbuy": [],
        "tsell": [],
        "rv_term_12": [],
        "gk_term_12": [],
        "tr24": [],
        "last_5m_open_ms": None,
        "last_5m_close": math.nan,
    }


def _update_symbol_features(
    *,
    sym: str,
    obs: BarFeaturesInput | None,
    b: dict[str, Any],
    st: dict[str, Any],
    t_idx: int,
    track_derisk: bool,
    derisk_long_hours: int,
) -> tuple[bool, float, float, dict[str, Any]]:
    """Update one symbol's causal rolling buffers and return (trad, close, bret, feat_dict)."""
    trad = bool(obs is not None and obs.tradable and math.isfinite(obs.close) and obs.close > 0.0)
    close_val = math.nan
    bret_val = 0.0

    if trad:
        assert obs is not None
        h_v, l_v, c_v = obs.high, obs.low, obs.close
        qv_v = obs.quote_volume
        tb_v, ts_v = obs.taker_buy_vol, obs.taker_sell_vol
        rv_v, up_v, dn_v = obs.rv_5m, obs.up_rv_5m, obs.dn_rv_5m
        gk_v, prem_v = obs.gk_5m, obs.prem_mean
        log_v = math.log(c_v)
        close_val = c_v
        st["last_close"][sym] = enc_float(c_v)
    else:
        h_v = l_v = c_v = math.nan
        qv_v = tb_v = ts_v = math.nan
        rv_v = up_v = dn_v = gk_v = prem_v = math.nan
        log_v = math.nan

    # Forward-filled close and bar return for risk_budget sleeve vol
    prev_ff = b["ffill_close"]
    curr_ff = c_v if math.isfinite(c_v) else prev_ff
    b["prev_ffill_close"] = prev_ff
    b["ffill_close"] = curr_ff
    if t_idx >= 1 and math.isfinite(curr_ff) and math.isfinite(prev_ff):
        r_raw = curr_ff / max(prev_ff, EPS) - 1.0
        if math.isfinite(r_raw):
            bret_val = max(-0.5, min(1.0, r_raw))

    # Log return r1
    prev_log = b["log_c"][-1] if b["log_c"] else math.nan
    r1_v = (
        (log_v - prev_log) if (math.isfinite(log_v) and math.isfinite(prev_log)) else math.nan
    )

    append_capped(b["log_c"], log_v, 721)
    append_capped(b["r1"], r1_v, 168)
    append_capped(b["high"], h_v, 24)
    append_capped(b["low"], l_v, 73)
    append_capped(b["close"], c_v, 25)
    append_capped(b["rv_5m"], rv_v, 168)
    if track_derisk:
        append_capped(b["rv_derisk"], rv_v if math.isfinite(rv_v) else 0.0, derisk_long_hours)
    append_capped(b["gk_5m"], gk_v, 168)
    append_capped(b["up_rv_5m"], up_v, 24)
    append_capped(b["dn_rv_5m"], dn_v, 24)
    append_capped(b["prem_mean"], prem_v, 24)
    append_capped(b["qvol"], qv_v, 24)

    qvol_pos_v = qv_v if (math.isfinite(qv_v) and qv_v > 0.0) else math.nan
    append_capped(b["qvol_pos"], qvol_pos_v, 168)

    amihud_v = (
        math.sqrt(max(rv_v, 0.0)) / (qvol_pos_v + EPS)
        if (math.isfinite(rv_v) and math.isfinite(qvol_pos_v))
        else math.nan
    )
    append_capped(b["amihud"], amihud_v, 168)

    p_imb_1h = (
        (tb_v - ts_v) / (tb_v + ts_v + EPS)
        if (math.isfinite(tb_v) and math.isfinite(ts_v))
        else math.nan
    )
    qflow_1h_v = (
        qvol_pos_v * p_imb_1h
        if (math.isfinite(qvol_pos_v) and math.isfinite(p_imb_1h))
        else math.nan
    )
    append_capped(b["qflow_1h"], qflow_1h_v, 12)
    append_capped(b["tbuy"], tb_v, 12)
    append_capped(b["tsell"], ts_v, 12)

    # Vol 7d (min_p=48 for B1/B2, min_p=72 for B3)
    std_48 = win_std(b["r1"], 168, 48)
    vol_7d_48_raw = max(std_48 * SQRT_24, 0.005) if math.isfinite(std_48) else math.nan
    vol_7d_48 = vol_7d_48_raw if math.isfinite(vol_7d_48_raw) else 0.03

    std_72 = win_std(b["r1"], 168, 72)
    vol_7d_72_raw = max(std_72 * SQRT_24, 0.005) if math.isfinite(std_72) else math.nan
    vol_7d_72 = vol_7d_72_raw if math.isfinite(vol_7d_72_raw) else 0.03

    # A1 / S25-03 term structure features
    rv12 = win_sum(b["rv_5m"], 12, 12)
    rv168 = win_sum(b["rv_5m"], 168, 84)
    gk12 = win_sum(b["gk_5m"], 12, 12)
    gk168 = win_sum(b["gk_5m"], 168, 84)
    rv_term_12 = (
        math.sqrt(max(rv12, 0.0) / (max(rv168, 0.0) * (12.0 / 168.0) + EPS))
        if (math.isfinite(rv12) and math.isfinite(rv168))
        else math.nan
    )
    gk_term_12 = (
        math.sqrt(max(gk12, 0.0) / (max(gk168, 0.0) * (12.0 / 168.0) + EPS))
        if (math.isfinite(gk12) and math.isfinite(gk168))
        else math.nan
    )
    append_capped(b["rv_term_12"], rv_term_12, 60)
    append_capped(b["gk_term_12"], gk_term_12, 60)

    rv12_pmin48 = (
        win_min(b["rv_term_12"][:-12], 48, 24) if len(b["rv_term_12"]) > 12 else math.nan
    )
    gk12_pmin48 = (
        win_min(b["gk_term_12"][:-12], 48, 24) if len(b["gk_term_12"]) > 12 else math.nan
    )

    hi12 = win_max(b["high"], 12, 12)
    lo12 = win_min(b["low"], 12, 12)
    clv12 = (
        (2.0 * c_v - hi12 - lo12) / (hi12 - lo12 + EPS)
        if (math.isfinite(c_v) and math.isfinite(hi12) and math.isfinite(lo12))
        else math.nan
    )
    ret12 = (
        (b["log_c"][-1] - b["log_c"][-13])
        if (
            len(b["log_c"]) >= 13
            and math.isfinite(b["log_c"][-1])
            and math.isfinite(b["log_c"][-13])
        )
        else math.nan
    )
    abs_r1_12 = win_sum(
        [abs(x) if math.isfinite(x) else math.nan for x in b["r1"][-12:]], 12, 12
    )
    er12 = (
        abs(ret12) / (abs_r1_12 + EPS)
        if (math.isfinite(ret12) and math.isfinite(abs_r1_12))
        else math.nan
    )

    ret_14d = (
        (b["log_c"][-1] - b["log_c"][-337])
        if (
            len(b["log_c"]) >= 337
            and math.isfinite(b["log_c"][-1])
            and math.isfinite(b["log_c"][-337])
        )
        else math.nan
    )
    ret_30d = (
        (b["log_c"][-1] - b["log_c"][-721])
        if (
            len(b["log_c"]) >= 721
            and math.isfinite(b["log_c"][-1])
            and math.isfinite(b["log_c"][-721])
        )
        else math.nan
    )
    if math.isfinite(ret_14d) and math.isfinite(ret_30d):
        a2_reg = (
            1
            if (ret_14d > 0.0 and ret_30d > 0.0)
            else (-1 if (ret_14d < 0.0 and ret_30d < 0.0) else 0)
        )
    else:
        a2_reg = 0

    prem_24h = win_mean(b["prem_mean"], 24, 12)
    prem_pass = (not math.isfinite(prem_24h)) or (prem_24h > -5.0 * 1e-4)

    # B2 Crisis features
    lo_prev_72 = win_min(b["low"][:-1], 72, 72) if len(b["low"]) >= 73 else math.nan
    up_24 = win_sum(b["up_rv_5m"], 24, 12)
    dn_24 = win_sum(b["dn_rv_5m"], 24, 12)
    rsj_24h = (
        (up_24 - dn_24) / (up_24 + dn_24 + EPS)
        if (math.isfinite(up_24) and math.isfinite(dn_24))
        else math.nan
    )
    rv_base = win_mean(b["rv_5m"], 168, 72)
    dn_mean_24 = win_mean(b["dn_rv_5m"], 24, 12)
    dn_rat_24h = (
        dn_mean_24 / (rv_base + EPS)
        if (math.isfinite(dn_mean_24) and math.isfinite(rv_base))
        else math.nan
    )
    qvol_24h = win_mean(b["qvol"], 24, 12)

    # B3 Microstructure features
    q168_med = win_median(b["qvol_pos"], 168, 72)
    q24_med = win_median(b["qvol_pos"], 24, 12)
    liq_ok_b3 = (
        math.isfinite(q168_med)
        and q168_med >= 10_000_000.0
        and math.isfinite(q24_med)
        and q24_med >= 8_000_000.0
        and math.isfinite(qvol_pos_v)
        and qvol_pos_v >= 5_000_000.0
    )

    am_12 = win_mean(b["amihud"], 12, 12)
    am_168 = win_mean(b["amihud"], 168, 72)
    am_rel = (
        am_12 / (am_168 + EPS)
        if (math.isfinite(am_12) and math.isfinite(am_168))
        else math.nan
    )
    qvol_base = win_mean(b["qvol_pos"], 168, 72)
    qflow_sum = win_sum(b["qflow_1h"], 12, 12)
    qflow = (
        qflow_sum / (qvol_base + EPS)
        if (math.isfinite(qflow_sum) and math.isfinite(qvol_base))
        else math.nan
    )

    rv_mean_12 = win_mean(b["rv_5m"], 12, 12)
    rv_rel = (
        rv_mean_12 / (rv_base + EPS)
        if (math.isfinite(rv_mean_12) and math.isfinite(rv_base))
        else math.nan
    )
    rv_max_12 = win_max(b["rv_5m"], 12, 12)
    rv_burst = (
        rv_max_12 / (rv_mean_12 + EPS)
        if (math.isfinite(rv_max_12) and math.isfinite(rv_mean_12))
        else math.nan
    )
    tb_diff = [
        (tb - ts) if (math.isfinite(tb) and math.isfinite(ts)) else math.nan
        for tb, ts in zip(b["tbuy"], b["tsell"], strict=True)
    ]
    tb_sum = [
        (tb + ts) if (math.isfinite(tb) and math.isfinite(ts)) else math.nan
        for tb, ts in zip(b["tbuy"], b["tsell"], strict=True)
    ]
    p_imb_n = win_sum(tb_diff, 12, 12)
    p_imb_d = win_sum(tb_sum, 12, 12)
    p_imb = (
        p_imb_n / (p_imb_d + EPS)
        if (math.isfinite(p_imb_n) and math.isfinite(p_imb_d))
        else math.nan
    )

    # Causal 24h ATR (168h rolling mean of 24h True Range) for CatastropheStopSpecV2
    hi24 = win_max(b["high"], 24, 12)
    lo24 = win_min(b["low"], 24, 12)
    c24 = b["close"][-25] if len(b["close"]) >= 25 else math.nan
    if math.isfinite(hi24) and math.isfinite(lo24):
        tr24 = hi24 - lo24
        if math.isfinite(c24):
            tr24 = max(tr24, abs(hi24 - c24), abs(lo24 - c24))
    else:
        tr24 = math.nan
    append_capped(b["tr24"], tr24, 168)
    atr_24h_val = win_mean(b["tr24"], 168, 24)
    if not math.isfinite(atr_24h_val) and math.isfinite(tr24):
        atr_24h_val = tr24
    st["last_atr_24h"][sym] = (
        enc_float(atr_24h_val) if (math.isfinite(atr_24h_val) and atr_24h_val > 0.0) else None
    )

    feat_dict: dict[str, Any] = {
        "trad": trad,
        "close": c_v,
        "qvol": qv_v,
        "qvol_pos": qvol_pos_v,
        "vol_7d_48": vol_7d_48,
        "vol_7d_72": vol_7d_72,
        "vol_7d_72_fin": math.isfinite(vol_7d_72_raw),
        "rv_term_12": rv_term_12,
        "gk_term_12": gk_term_12,
        "rv12_pmin48": rv12_pmin48,
        "gk12_pmin48": gk12_pmin48,
        "clv12": clv12,
        "ret12": ret12,
        "er12": er12,
        "a2_reg": a2_reg,
        "prem_pass": prem_pass,
        "lo_prev_72": lo_prev_72,
        "rsj_24h": rsj_24h,
        "dn_rat_24h": dn_rat_24h,
        "qvol_24h": qvol_24h,
        "liq_ok_b3": liq_ok_b3,
        "am_rel": am_rel,
        "qflow": qflow,
        "rv_rel": rv_rel,
        "rv_burst": rv_burst,
        "p_imb": p_imb,
    }
    return trad, close_val, bret_val, feat_dict


class SP2PortfolioEngine:
    """Restart-safe incremental pure-stdlib engine for SPACK2 5-sleeve portfolios."""

    def __init__(
        self,
        *,
        symbols: Sequence[str],
        parameters: Mapping[str, Any],
        execution_profile: ExecutionProfileSpecV2,
        s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
        sleeve_registry: Mapping[str, SleeveHandler] = SLEEVE_REGISTRY,
    ) -> None:
        self.symbols: tuple[str, ...] = tuple(require_symbol(s) for s in symbols)
        self.sym_to_idx: dict[str, int] = {s: i for i, s in enumerate(self.symbols)}
        self.execution_profile = execution_profile
        self.s2_max_staleness_ms = int(s2_max_staleness_ms)
        self.sleeve_registry: Mapping[str, SleeveHandler] = sleeve_registry

        self.architecture: str = str(parameters.get("architecture", "risk_budget")).lower()
        self.base_architecture: str = str(
            parameters.get("base_architecture", self.architecture)
        ).lower()
        require_contract(
            self.architecture in ("static_ew", "risk_budget", "barbell", "regime_derisk"),
            "INVALID_ARCHITECTURE",
            self.architecture,
        )
        self.eff_base: str = (
            self.base_architecture if self.architecture == "regime_derisk" else self.architecture
        )
        raw_units = parameters.get("units", UNITS_3M_5SLEEVE)
        self.units: tuple[str, ...] = tuple(str(u) for u in raw_units)
        require_contract(
            len(self.units) > 0 and all(u in CANONICAL_UNIT_SPECS for u in self.units),
            "INVALID_PORTFOLIO_UNITS",
        )
        require_contract(
            not (TA2_ES_UNIT_ID in self.units and TA2_3M_UNIT_ID in self.units),
            "DUPLICATE_B3B_UNIT",
        )
        self._sleeve_handlers: dict[str, SleeveHandler] = {
            uid: get_sleeve_handler(uid, self.sleeve_registry) for uid in self.units
        }

        self.gross_scale: float = float(
            parse_strict_decimal(parameters.get("gross_scale", "1"), "gross_scale", positive=True)
        )
        self.enforce_satellite_caps: bool = bool(parameters.get("enforce_satellite_caps", True))
        require_contract(self.enforce_satellite_caps is True, "SATELLITE_CAPS_REQUIRED")

        self.vol_lookback_hours: int = int(parameters.get("vol_lookback_hours", 1440))
        self.vol_min_periods: int = int(parameters.get("vol_min_periods", 168))
        self.vol_floor: float = float(
            parse_strict_decimal(parameters.get("vol_floor", "0.0005"), "vol_floor", positive=True)
        )
        self.vol_default: float = float(
            parse_strict_decimal(
                parameters.get("vol_default", "0.002"), "vol_default", positive=True
            )
        )

        self.derisk_vol_ratio: float = float(
            parse_strict_decimal(
                parameters.get("derisk_vol_ratio", "1.8"), "derisk_vol_ratio", positive=True
            )
        )
        self.derisk_scale: float = float(
            parse_strict_decimal(
                parameters.get("derisk_scale", "0.65"), "derisk_scale", positive=True
            )
        )
        self.derisk_short_hours: int = int(parameters.get("derisk_short_hours", 168))
        self.derisk_long_hours: int = int(parameters.get("derisk_long_hours", 1440))
        self.derisk_hysteresis: float = float(
            parse_strict_decimal(
                parameters.get("derisk_hysteresis", "0.15"),
                "derisk_hysteresis",
                nonnegative=True,
            )
        )

        raw_alloc = parameters.get("allocations")
        self.allocations: dict[str, float] = {}
        if raw_alloc is not None:
            for u in self.units:
                self.allocations[u] = float(
                    parse_strict_decimal(raw_alloc[u], f"allocations[{u}]", positive=True)
                )

        raw_rb = parameters.get("risk_budgets")
        self.risk_budgets: dict[str, float] = {}
        if self.eff_base == "risk_budget":
            if raw_rb is None:
                for u in self.units:
                    self.risk_budgets[u] = 1.0 / len(self.units)
            else:
                for u in self.units:
                    self.risk_budgets[u] = float(
                        parse_strict_decimal(raw_rb[u], f"risk_budgets[{u}]", positive=True)
                    )

        raw_cap = parameters.get("reference_capital_usdt")
        self.default_ref_cap: Decimal | None = parse_strict_decimal(
            raw_cap, "reference_capital_usdt", allow_none=True, positive=True
        )
        self.anchor_symbols: tuple[str, ...] = (
            tuple(s for s in ("BTCUSDT", "ETHUSDT") if s in self.sym_to_idx) or self.symbols
        )

    def fresh_state_dict(self) -> dict[str, Any]:
        """Return a fresh mutable internal state dict prior to bar 0."""
        sym_bufs = {s: _empty_symbol_buffers() for s in self.symbols}
        unit_pos: dict[str, dict[str, dict[str, Any]]] = {}
        for uid in self.units:
            spec = CANONICAL_UNIT_SPECS[uid]
            unit_syms = [s for s in spec["symbols"] if s in self.sym_to_idx]
            handler = self._sleeve_handlers[uid]
            unit_pos[uid] = {s: handler.new_position() for s in unit_syms}
        return {
            "bar_count": 0,
            "last_end_ms": None,
            "sym": sym_bufs,
            "unit_pos": unit_pos,
            "prev_sleeve_w": {uid: [0.0] * len(self.symbols) for uid in self.units},
            "hp_buf": {uid: [] for uid in self.units},
            "derisk_ratio_buf": {s: [] for s in self.anchor_symbols},
            "derisk_prev_ratio_24": {s: math.nan for s in self.anchor_symbols},
            "derisked": False,
            "held_db": [0.0] * len(self.symbols),
            "held_exec": [0.0] * len(self.symbols),
            "last_target_weights": {s: "0" for s in self.symbols},
            "last_close": {s: None for s in self.symbols},
            "last_atr_24h": {s: None for s in self.symbols},
            "s2_history": {k: [] for k in REQUIRED_S2_SERIES_WAVE0},
        }

    def serialize_state(self, st: Mapping[str, Any]) -> dict[str, Any]:
        """Serialize internal engine state into a 100% binary-float-free canonical dict."""
        sym_out: dict[str, Any] = {}
        for s in self.symbols:
            b = st["sym"][s]
            sym_out[s] = {
                "log_c": enc_packed_buf(b["log_c"], assume_canonical=True),
                "r1": enc_packed_buf(b["r1"], assume_canonical=True),
                "high": enc_packed_buf(b["high"], assume_canonical=True),
                "low": enc_packed_buf(b["low"], assume_canonical=True),
                "close": enc_packed_buf(b["close"], assume_canonical=True),
                "ffill_close": enc_float(b["ffill_close"]),
                "prev_ffill_close": enc_float(b["prev_ffill_close"]),
                "rv_5m": enc_buf(b["rv_5m"]),
                "rv_derisk": (
                    enc_packed_buf(b["rv_derisk"], assume_canonical=True)
                    if self.architecture == "regime_derisk"
                    else enc_packed_buf((), assume_canonical=True)
                ),
                "gk_5m": enc_buf(b["gk_5m"]),
                "up_rv_5m": enc_packed_buf(b["up_rv_5m"], assume_canonical=True),
                "dn_rv_5m": enc_packed_buf(b["dn_rv_5m"], assume_canonical=True),
                "prem_mean": enc_packed_buf(b["prem_mean"], assume_canonical=True),
                "qvol": enc_packed_buf(b["qvol"], assume_canonical=True),
                "qvol_pos": enc_packed_buf(b["qvol_pos"], assume_canonical=True),
                "amihud": enc_packed_buf(b["amihud"], assume_canonical=True),
                "qflow_1h": enc_packed_buf(b["qflow_1h"], assume_canonical=True),
                "tbuy": enc_packed_buf(b["tbuy"], assume_canonical=True),
                "tsell": enc_packed_buf(b["tsell"], assume_canonical=True),
                "rv_term_12": enc_packed_buf(b["rv_term_12"], assume_canonical=True),
                "gk_term_12": enc_packed_buf(b["gk_term_12"], assume_canonical=True),
                "tr24": enc_packed_buf(b["tr24"], assume_canonical=True),
                "last_5m_open_ms": b["last_5m_open_ms"],
                "last_5m_close": enc_float(b["last_5m_close"]),
            }

        upos_out: dict[str, Any] = {}
        for uid in self.units:
            handler = self._sleeve_handlers[uid]
            upos_out[uid] = {
                s: handler.serialize_position(p) for s, p in sorted(st["unit_pos"][uid].items())
            }

        s2_out = {
            k: [[int(ms), enc_float(v)] for ms, v in st["s2_history"].get(k, ())]
            for k in REQUIRED_S2_SERIES_WAVE0
        }

        return {
            "schema": "SP2_ENGINE_STATE_V4",
            "bar_count": int(st["bar_count"]),
            "last_end_ms": st["last_end_ms"],
            "sym": sym_out,
            "unit_pos": upos_out,
            "prev_sleeve_w": {uid: enc_buf(st["prev_sleeve_w"][uid]) for uid in self.units},
            "hp_buf": {
                uid: enc_packed_buf(st["hp_buf"][uid], assume_canonical=True) for uid in self.units
            },
            "derisk_ratio_buf": (
                {
                    s: enc_packed_buf(st["derisk_ratio_buf"][s], assume_canonical=True)
                    for s in self.anchor_symbols
                }
                if self.architecture == "regime_derisk"
                else {}
            ),
            "derisk_prev_ratio_24": (
                {s: enc_float(st["derisk_prev_ratio_24"][s]) for s in self.anchor_symbols}
                if self.architecture == "regime_derisk"
                else {}
            ),
            "derisked": bool(st["derisked"]),
            "held_db": enc_buf(st["held_db"]),
            "held_exec": enc_buf(st["held_exec"]),
            "last_target_weights": {s: str(st["last_target_weights"][s]) for s in self.symbols},
            "last_close": {s: st["last_close"][s] for s in self.symbols},
            "last_atr_24h": {s: st["last_atr_24h"][s] for s in self.symbols},
            "s2_history": s2_out,
        }

    def deserialize_state(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Restore mutable internal engine state losslessly from StrategyStateV2.payload."""
        if not payload:
            return self.fresh_state_dict()
        require_contract(
            payload.get("schema") == "SP2_ENGINE_STATE_V4",
            "INVALID_SP2_STATE_SCHEMA",
        )
        st = self.fresh_state_dict()
        st["bar_count"] = require_exact_int(payload["bar_count"], "bar_count", minimum=0)
        raw_last_end = payload["last_end_ms"]
        st["last_end_ms"] = (
            None
            if raw_last_end is None
            else require_exact_int(raw_last_end, "last_end_ms", minimum=1)
        )

        raw_sym = payload["sym"]
        for s in self.symbols:
            rs = raw_sym[s]
            raw_l5m = rs.get("last_5m_open_ms")
            st["sym"][s] = {
                "log_c": dec_packed_buf(rs["log_c"]),
                "r1": dec_packed_buf(rs["r1"]),
                "high": dec_packed_buf(rs["high"]),
                "low": dec_packed_buf(rs["low"]),
                "close": dec_packed_buf(rs["close"]),
                "ffill_close": dec_float(rs["ffill_close"]),
                "prev_ffill_close": dec_float(rs["prev_ffill_close"]),
                "rv_5m": dec_packed_buf(rs["rv_5m"]),
                "rv_derisk": dec_packed_buf(rs.get("rv_derisk", ())),
                "gk_5m": dec_packed_buf(rs["gk_5m"]),
                "up_rv_5m": dec_packed_buf(rs["up_rv_5m"]),
                "dn_rv_5m": dec_packed_buf(rs["dn_rv_5m"]),
                "prem_mean": dec_packed_buf(rs["prem_mean"]),
                "qvol": dec_packed_buf(rs["qvol"]),
                "qvol_pos": dec_packed_buf(rs["qvol_pos"]),
                "amihud": dec_packed_buf(rs["amihud"]),
                "qflow_1h": dec_packed_buf(rs["qflow_1h"]),
                "tbuy": dec_packed_buf(rs["tbuy"]),
                "tsell": dec_packed_buf(rs["tsell"]),
                "rv_term_12": dec_packed_buf(rs["rv_term_12"]),
                "gk_term_12": dec_packed_buf(rs["gk_term_12"]),
                "tr24": dec_packed_buf(rs["tr24"]),
                "last_5m_open_ms": (
                    None
                    if raw_l5m is None
                    else require_exact_int(raw_l5m, f"sym[{s}].last_5m_open_ms", minimum=0)
                ),
                "last_5m_close": dec_float(rs.get("last_5m_close")),
            }

        raw_upos = payload["unit_pos"]
        for uid in self.units:
            handler = self._sleeve_handlers[uid]
            for s in st["unit_pos"][uid]:
                st["unit_pos"][uid][s] = handler.deserialize_position(raw_upos[uid][s], uid, s)

        for uid in self.units:
            psw = dec_buf(payload["prev_sleeve_w"][uid])
            require_contract(
                len(psw) == len(self.symbols) and all(math.isfinite(v) for v in psw),
                "INVALID_PREV_SLEEVE_W",
            )
            st["prev_sleeve_w"][uid] = psw
            st["hp_buf"][uid] = dec_packed_buf(payload["hp_buf"][uid])

        if self.architecture == "regime_derisk":
            for s in self.anchor_symbols:
                st["derisk_ratio_buf"][s] = dec_packed_buf(payload["derisk_ratio_buf"][s])
                st["derisk_prev_ratio_24"][s] = dec_float(payload["derisk_prev_ratio_24"][s])
        require_contract(type(payload["derisked"]) is bool, "INVALID_DERISKED_BOOL")
        st["derisked"] = payload["derisked"]
        held_db = dec_buf(payload["held_db"])
        held_exec = dec_buf(payload["held_exec"])
        require_contract(
            len(held_db) == len(self.symbols) and all(math.isfinite(v) for v in held_db),
            "INVALID_HELD_DB_STATE",
        )
        require_contract(
            len(held_exec) == len(self.symbols) and all(math.isfinite(v) for v in held_exec),
            "INVALID_HELD_EXEC_STATE",
        )
        st["held_db"] = held_db
        st["held_exec"] = held_exec
        st["last_target_weights"] = {s: str(payload["last_target_weights"][s]) for s in self.symbols}
        st["last_close"] = {s: payload["last_close"][s] for s in self.symbols}
        st["last_atr_24h"] = {s: payload["last_atr_24h"][s] for s in self.symbols}
        raw_s2 = payload.get("s2_history") or {}
        s2_hist: dict[str, list[tuple[int, float]]] = {}
        for k in REQUIRED_S2_SERIES_WAVE0:
            entries: list[tuple[int, float]] = []
            for pair in raw_s2.get(k, ()):
                ms_i = require_exact_int(pair[0], f"s2_history[{k}].ms", minimum=0)
                val_f = dec_float(pair[1])
                require_contract(math.isfinite(val_f), "NON_FINITE_S2_HISTORY", k)
                entries.append((ms_i, val_f))
            s2_hist[k] = entries
        st["s2_history"] = s2_hist
        return st

    def _evaluate_s2(
        self,
        st: dict[str, Any],
        decision_ms: int,
        s2_snapshot: S2SnapshotV2 | None,
    ) -> tuple[bool, bool, dict[str, bool]]:
        """Evaluate S2 macro risk-off gate as-of decision_ms with deterministic degradation."""
        return evaluate_s2_gate(
            st["s2_history"],
            decision_ms,
            s2_snapshot,
            s2_max_staleness_ms=self.s2_max_staleness_ms,
        )

    def step_bar(
        self,
        st: dict[str, Any],
        decision_ms: int,
        bars_by_sym: Mapping[str, BarFeaturesInput],
        *,
        s2_snapshot: S2SnapshotV2 | None = None,
        ref_cap_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
    ) -> tuple[dict[str, Decimal], dict[str, Any]]:
        """Advance engine by one causal 1h bar and return (target_weights, diagnostics)."""
        t_idx = int(st["bar_count"])
        n_sym = len(self.symbols)

        # 1. Update per-symbol rolling feature buffers & compute causal indicators.
        close_row: list[float] = [math.nan] * n_sym
        bret_row: list[float] = [0.0] * n_sym
        feats: dict[str, dict[str, Any]] = {}
        for j, sym in enumerate(self.symbols):
            _, close_row[j], bret_row[j], feats[sym] = _update_symbol_features(
                sym=sym,
                obs=bars_by_sym.get(sym),
                b=st["sym"][sym],
                st=st,
                t_idx=t_idx,
                track_derisk=(
                    self.architecture == "regime_derisk" and sym in self.anchor_symbols
                ),
                derisk_long_hours=self.derisk_long_hours,
            )

        # 2. Evaluate S2 macro risk-off gate causally as-of decision_ms.
        s2_riskoff, s2_degraded, s2_fresh = self._evaluate_s2(st, decision_ms, s2_snapshot)
        n3_long_scale = 0.25 if s2_riskoff else 1.0

        # 3. Advance all selected frozen units (start_idx=168 matches Research exactly).
        sleeve_rows: dict[str, list[float]] = {}
        for uid in self.units:
            row = [0.0] * n_sym
            if t_idx >= 168:
                spec = CANONICAL_UNIT_SPECS[uid]
                unit_syms = [s for s in spec["symbols"] if s in self.sym_to_idx]
                handler = self._sleeve_handlers[uid]
                ctx = SleeveContext(
                    decision_ms=decision_ms,
                    n3_long_scale=n3_long_scale,
                    unit_sym_count=len(unit_syms),
                )
                for sym in unit_syms:
                    j = self.sym_to_idx[sym]
                    row[j] = handler.step_symbol(st["unit_pos"][uid][sym], feats[sym], ctx)
            sleeve_rows[uid] = row

        # 4. Combine sleeves according to portfolio architecture.
        raw_net, shares_diag = combine_sleeves_row(
            eff_base=self.eff_base,
            units=self.units,
            sleeve_rows=sleeve_rows,
            n_sym=n_sym,
            t_idx=t_idx,
            bret_row=bret_row,
            gross_scale=self.gross_scale,
            allocations=self.allocations,
            risk_budgets=self.risk_budgets,
            enforce_satellite_caps=self.enforce_satellite_caps,
            vol_lookback_hours=self.vol_lookback_hours,
            vol_min_periods=self.vol_min_periods,
            vol_floor=self.vol_floor,
            vol_default=self.vol_default,
            hp_buf=st["hp_buf"],
            prev_sleeve_w=st["prev_sleeve_w"],
        )

        # 5. Optional regime_derisk causal RV shock scaler.
        derisk_scaler = 1.0
        if self.architecture == "regime_derisk":
            derisk_scaler = apply_regime_derisk_step(
                st,
                raw_net,
                anchor_symbols=self.anchor_symbols,
                derisk_short_hours=self.derisk_short_hours,
                derisk_long_hours=self.derisk_long_hours,
                derisk_vol_ratio=self.derisk_vol_ratio,
                derisk_hysteresis=self.derisk_hysteresis,
                derisk_scale=self.derisk_scale,
            )

        # 6. Post-netting execution profile + zero-tolerance downward quantization.
        eff_cap = ref_cap_usdt if ref_cap_usdt is not None else self.default_ref_cap
        step_by_j: list[float] = []
        minn_by_j: list[float] = []
        fmap = filter_specs if filter_specs is not None else DEFAULT_FILTER_SPECS
        for sym in self.symbols:
            spec_s = fmap.get(sym) or DEFAULT_FILTER_SPECS.get(sym)
            if spec_s is None:
                step_by_j.append(0.001)
                minn_by_j.append(100.0)
            else:
                step_val = spec_s.get("step_size", spec_s.get("lot_step", Decimal("0.001")))
                minn_val = spec_s.get("min_notional", Decimal("100"))
                step_by_j.append(float(step_val))
                minn_by_j.append(float(minn_val))

        prof = self.execution_profile
        quantized, next_db, next_exec = apply_execution_profile_step(
            self.symbols,
            raw_net,
            close_row,
            st["held_db"],
            st["held_exec"],
            btc_policy=prof.btc_policy,
            deadband_abs=float(prof.deadband_abs),
            deadband_rel=float(prof.deadband_rel),
            max_gross_leverage=prof.max_gross_leverage,
            max_leg_leverage=prof.max_leg_leverage,
            min_notional_aware=prof.min_notional_aware,
            step_round_aware=prof.step_round_aware,
            min_notional_buffer=float(prof.min_notional_buffer),
            ref_cap=float(eff_cap) if eff_cap is not None else None,
            step_by_j=step_by_j,
            minn_by_j=minn_by_j,
            weight_quant=prof.weight_quant,
        )

        st["held_db"] = next_db
        st["held_exec"] = next_exec
        st["bar_count"] = t_idx + 1
        st["last_end_ms"] = int(decision_ms)
        st["last_target_weights"] = {
            s: format_canonical_decimal(quantized[s]) or "0" for s in self.symbols
        }

        gross_dec = sum((abs(w) for w in quantized.values()), ZERO)
        diag = {
            "bar_count": st["bar_count"],
            "last_end_ms": st["last_end_ms"],
            "gross_leverage": format_canonical_decimal(gross_dec) or "0",
            "s2_riskoff": s2_riskoff,
            "s2_degraded": s2_degraded,
            "s2_series_fresh": s2_fresh,
            "derisk_scaler": format_canonical_decimal(Decimal(repr(derisk_scaler))) or "1",
            "sleeve_shares": shares_diag,
        }
        return quantized, diag


__all__ = [
    "BarFeaturesInput",
    "SP2PortfolioEngine",
]
