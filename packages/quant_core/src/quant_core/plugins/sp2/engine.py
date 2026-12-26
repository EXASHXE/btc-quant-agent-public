"""Restart-safe incremental pure-stdlib engine for SPACK2 5-sleeve portfolios (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

import math
from collections import OrderedDict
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
    enc_buf,
    enc_float,
    win_max,
    win_mean,
    win_min,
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

_STATE_CACHE_MAX: int = 4
_isfinite = math.isfinite
_fsum = math.fsum
_sqrt = math.sqrt
_repr = repr
_nan: float = math.nan

_SYM_BUF_FIELDS: tuple[str, ...] = (
    "log_c",
    "r1",
    "high",
    "low",
    "close",
    "rv_5m",
    "gk_5m",
    "up_rv_5m",
    "dn_rv_5m",
    "prem_mean",
    "qvol",
    "qvol_pos",
    "amihud",
    "qflow_1h",
    "tbuy",
    "tsell",
    "rv_term_12",
    "gk_term_12",
    "tr24",
)


def _enc_buf_with_cache(
    cur_buf: Sequence[float],
    prev_cached: tuple[tuple[str | None, ...], list[float]] | None,
) -> tuple[list[str | None], tuple[str | None, ...], list[float]]:
    """Encode a rolling float buffer incrementally against a previous verified snapshot.

    Returns ``(enc_list, enc_tuple, canonical_float_snapshot)`` where ``enc_list`` is
    guaranteed byte-identical to ``enc_buf(cur_buf)`` even under external mutations.
    """
    isfin = _isfinite
    rep = _repr
    nan = _nan
    if prev_cached is not None and type(cur_buf) is list:
        prev_enc, prev_floats = prev_cached
        n_cur = len(cur_buf)
        n_prev = len(prev_floats)
        if n_cur == n_prev:
            if n_cur == 0:
                return [], (), []
            if cur_buf[0] is prev_floats[0] and cur_buf[-1] is prev_floats[-1] and cur_buf == prev_floats:
                return list(prev_enc), prev_enc, prev_floats
            if (
                n_cur >= 2
                and cur_buf[0] is prev_floats[1]
                and cur_buf[-2] is prev_floats[-1]
                and cur_buf[:-1] == prev_floats[1:]
            ):
                last_v = cur_buf[-1]
                snap = list(cur_buf)
                if last_v == 0.0:
                    last_enc: str | None = "0"
                    snap[-1] = 0.0
                elif isfin(last_v):
                    last_enc = rep(last_v)
                else:
                    last_enc = None
                    snap[-1] = nan
                enc_list = list(prev_enc[1:])
                enc_list.append(last_enc)
                return enc_list, tuple(enc_list), snap
        elif n_cur == n_prev + 1:
            if n_prev == 0 or (
                cur_buf[0] is prev_floats[0]
                and cur_buf[-2] is prev_floats[-1]
                and cur_buf[:-1] == prev_floats
            ):
                last_v = cur_buf[-1]
                snap = list(cur_buf)
                if last_v == 0.0:
                    last_enc = "0"
                    snap[-1] = 0.0
                elif isfin(last_v):
                    last_enc = rep(last_v)
                else:
                    last_enc = None
                    snap[-1] = nan
                enc_list = list(prev_enc)
                enc_list.append(last_enc)
                return enc_list, tuple(enc_list), snap

    enc_list = []
    snap = []
    enc_append = enc_list.append
    snap_append = snap.append
    for v in cur_buf:
        if v == 0.0:
            enc_append("0")
            snap_append(0.0)
        elif isfin(v):
            enc_append(rep(v))
            snap_append(v)
        else:
            enc_append(None)
            snap_append(nan)
    return enc_list, tuple(enc_list), snap


def _dec_buf_with_cache(
    raw_buf: Sequence[object],
    cached: tuple[tuple[str | None, ...], list[float]] | None,
) -> list[float]:
    """Decode a rolling buffer from verified cache snapshot or fall back to ``dec_buf``."""
    if cached is not None:
        enc_tuple, floats_snap = cached
        t = type(raw_buf)
        if t is tuple:
            if raw_buf == enc_tuple:
                return list(floats_snap)
        elif t is list and len(raw_buf) == len(enc_tuple) and tuple(raw_buf) == enc_tuple:
            return list(floats_snap)
    return dec_buf(raw_buf)


def _win_sum_count(seg: Sequence[float]) -> tuple[float, int]:
    """Return ``(fsum(finite_vals), count_finite)`` over a window segment."""
    try:
        s = _fsum(seg)
        if _isfinite(s):
            return s, len(seg)
    except (ValueError, OverflowError):
        pass
    fin = list(filter(_isfinite, seg))
    return _fsum(fin), len(fin)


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

    # Vol 7d (min_p=48 for B1/B2, min_p=72 for B3) — single pass over r1[168]
    r1_buf = b["r1"]
    r1_seg = r1_buf[-168:] if len(r1_buf) > 168 else r1_buf
    r1_fin: Sequence[float]
    try:
        r1_sum = _fsum(r1_seg)
        if _isfinite(r1_sum):
            r1_fin = r1_seg
        else:
            r1_fin = list(filter(_isfinite, r1_seg))
            r1_sum = _fsum(r1_fin)
    except (ValueError, OverflowError):
        r1_fin = list(filter(_isfinite, r1_seg))
        r1_sum = _fsum(r1_fin)
    r1_n = len(r1_fin)
    if r1_n >= 48:
        r1_mean = r1_sum / r1_n
        r1_ss = _fsum([(d := v - r1_mean) * d for v in r1_fin])
        std_val = _sqrt(max(0.0, r1_ss / (r1_n - 1)))
        vol_7d_48_raw = max(std_val * SQRT_24, 0.005) if _isfinite(std_val) else _nan
        vol_7d_48 = vol_7d_48_raw if _isfinite(vol_7d_48_raw) else 0.03
        if r1_n >= 72:
            vol_7d_72_raw = vol_7d_48_raw
            vol_7d_72 = vol_7d_48
        else:
            vol_7d_72_raw = _nan
            vol_7d_72 = 0.03
    else:
        vol_7d_48 = 0.03
        vol_7d_72_raw = _nan
        vol_7d_72 = 0.03

    # A1 / S25-03 term structure + B2/B3 shared rv_5m stats (avoid duplicate scans)
    rv_buf = b["rv_5m"]
    rv12_seg = rv_buf[-12:] if len(rv_buf) > 12 else rv_buf
    rv12_sum, rv12_n = _win_sum_count(rv12_seg)
    if rv12_n >= 12:
        rv12 = rv12_sum
        rv_mean_12 = rv12_sum / rv12_n
        rv_max_12 = max(rv12_seg) if rv12_n == len(rv12_seg) else max(filter(_isfinite, rv12_seg))
    else:
        rv12 = _nan
        rv_mean_12 = _nan
        rv_max_12 = _nan

    rv168_seg = rv_buf[-168:] if len(rv_buf) > 168 else rv_buf
    rv168_sum, rv168_n = _win_sum_count(rv168_seg)
    rv168 = rv168_sum if rv168_n >= 84 else _nan
    rv_base = (rv168_sum / rv168_n) if rv168_n >= 72 else _nan

    gk12 = win_sum(b["gk_5m"], 12, 12)
    gk168 = win_sum(b["gk_5m"], 168, 84)
    rv_term_12 = (
        _sqrt(max(rv12, 0.0) / (max(rv168, 0.0) * (12.0 / 168.0) + EPS))
        if (_isfinite(rv12) and _isfinite(rv168))
        else _nan
    )
    gk_term_12 = (
        _sqrt(max(gk12, 0.0) / (max(gk168, 0.0) * (12.0 / 168.0) + EPS))
        if (_isfinite(gk12) and _isfinite(gk168))
        else _nan
    )
    append_capped(b["rv_term_12"], rv_term_12, 60)
    append_capped(b["gk_term_12"], gk_term_12, 60)

    rv12_pmin48 = (
        win_min(b["rv_term_12"][:-12], 48, 24) if len(b["rv_term_12"]) > 12 else _nan
    )
    gk12_pmin48 = (
        win_min(b["gk_term_12"][:-12], 48, 24) if len(b["gk_term_12"]) > 12 else _nan
    )

    hi12 = win_max(b["high"], 12, 12)
    lo12 = win_min(b["low"], 12, 12)
    clv12 = (
        (2.0 * c_v - hi12 - lo12) / (hi12 - lo12 + EPS)
        if (_isfinite(c_v) and _isfinite(hi12) and _isfinite(lo12))
        else _nan
    )
    log_c = b["log_c"]
    log_last = log_c[-1]
    log_last_fin = _isfinite(log_last)
    ret12 = (
        (log_last - log_c[-13])
        if (len(log_c) >= 13 and log_last_fin and _isfinite(log_c[-13]))
        else _nan
    )
    r1_12 = r1_buf[-12:]
    if len(r1_12) == 12:
        try:
            if _isfinite(_fsum(r1_12)):
                abs_r1_12 = _fsum([abs(x) for x in r1_12])
            else:
                abs_r1_12 = _nan
        except (ValueError, OverflowError):
            abs_r1_12 = _nan
    else:
        abs_r1_12 = _nan
    er12 = (
        abs(ret12) / (abs_r1_12 + EPS)
        if (_isfinite(ret12) and _isfinite(abs_r1_12))
        else _nan
    )

    ret_14d = (
        (log_last - log_c[-337])
        if (len(log_c) >= 337 and log_last_fin and _isfinite(log_c[-337]))
        else _nan
    )
    ret_30d = (
        (log_last - log_c[-721])
        if (len(log_c) >= 721 and log_last_fin and _isfinite(log_c[-721]))
        else _nan
    )
    if _isfinite(ret_14d) and _isfinite(ret_30d):
        a2_reg = (
            1
            if (ret_14d > 0.0 and ret_30d > 0.0)
            else (-1 if (ret_14d < 0.0 and ret_30d < 0.0) else 0)
        )
    else:
        a2_reg = 0

    prem_24h = win_mean(b["prem_mean"], 24, 12)
    prem_pass = (not _isfinite(prem_24h)) or (prem_24h > -5.0 * 1e-4)

    # B2 Crisis features
    lo_prev_72 = win_min(b["low"][:-1], 72, 72) if len(b["low"]) >= 73 else _nan
    up_24 = win_sum(b["up_rv_5m"], 24, 12)
    dn_buf = b["dn_rv_5m"]
    dn_seg = dn_buf[-24:] if len(dn_buf) > 24 else dn_buf
    dn_sum, dn_n = _win_sum_count(dn_seg)
    dn_24 = dn_sum if dn_n >= 12 else _nan
    dn_mean_24 = (dn_sum / dn_n) if dn_n >= 12 else _nan
    rsj_24h = (
        (up_24 - dn_24) / (up_24 + dn_24 + EPS)
        if (_isfinite(up_24) and _isfinite(dn_24))
        else _nan
    )
    dn_rat_24h = (
        dn_mean_24 / (rv_base + EPS)
        if (_isfinite(dn_mean_24) and _isfinite(rv_base))
        else _nan
    )
    qvol_24h = win_mean(b["qvol"], 24, 12)

    # B3 Microstructure features — shared qvol_pos[168] & qvol_pos[24] scans
    qvp_buf = b["qvol_pos"]
    q168_seg = qvp_buf[-168:] if len(qvp_buf) > 168 else qvp_buf
    try:
        q168_sum = _fsum(q168_seg)
        if _isfinite(q168_sum):
            q168_n = len(q168_seg)
            if q168_n >= 72:
                qvol_base = q168_sum / q168_n
                q168_sorted = sorted(q168_seg)
                mid = q168_n // 2
                q168_med = (
                    q168_sorted[mid]
                    if (q168_n & 1)
                    else 0.5 * (q168_sorted[mid - 1] + q168_sorted[mid])
                )
            else:
                qvol_base = _nan
                q168_med = _nan
        else:
            q168_fin = list(filter(_isfinite, q168_seg))
            q168_n = len(q168_fin)
            if q168_n >= 72:
                qvol_base = _fsum(q168_fin) / q168_n
                q168_fin.sort()
                mid = q168_n // 2
                q168_med = (
                    q168_fin[mid]
                    if (q168_n & 1)
                    else 0.5 * (q168_fin[mid - 1] + q168_fin[mid])
                )
            else:
                qvol_base = _nan
                q168_med = _nan
    except (ValueError, OverflowError):
        q168_fin = list(filter(_isfinite, q168_seg))
        q168_n = len(q168_fin)
        if q168_n >= 72:
            qvol_base = _fsum(q168_fin) / q168_n
            q168_fin.sort()
            mid = q168_n // 2
            q168_med = (
                q168_fin[mid] if (q168_n & 1) else 0.5 * (q168_fin[mid - 1] + q168_fin[mid])
            )
        else:
            qvol_base = _nan
            q168_med = _nan

    if _isfinite(q168_med) and q168_med >= 10_000_000.0 and _isfinite(qvol_pos_v) and qvol_pos_v >= 5_000_000.0:
        q24_seg = qvp_buf[-24:] if len(qvp_buf) > 24 else qvp_buf
        q24_fin = list(filter(_isfinite, q24_seg))
        q24_n = len(q24_fin)
        if q24_n >= 12:
            q24_fin.sort()
            mid24 = q24_n // 2
            q24_med = q24_fin[mid24] if (q24_n & 1) else 0.5 * (q24_fin[mid24 - 1] + q24_fin[mid24])
            liq_ok_b3 = _isfinite(q24_med) and q24_med >= 8_000_000.0
        else:
            liq_ok_b3 = False
    else:
        liq_ok_b3 = False

    am_12 = win_mean(b["amihud"], 12, 12)
    am_168 = win_mean(b["amihud"], 168, 72)
    am_rel = (
        am_12 / (am_168 + EPS)
        if (_isfinite(am_12) and _isfinite(am_168))
        else _nan
    )
    qflow_sum = win_sum(b["qflow_1h"], 12, 12)
    qflow = (
        qflow_sum / (qvol_base + EPS)
        if (_isfinite(qflow_sum) and _isfinite(qvol_base))
        else _nan
    )

    rv_rel = (
        rv_mean_12 / (rv_base + EPS)
        if (_isfinite(rv_mean_12) and _isfinite(rv_base))
        else _nan
    )
    rv_burst = (
        rv_max_12 / (rv_mean_12 + EPS)
        if (_isfinite(rv_max_12) and _isfinite(rv_mean_12))
        else _nan
    )
    tbuy_b = b["tbuy"]
    tsell_b = b["tsell"]
    if len(tbuy_b) == 12 and len(tsell_b) == 12:
        tb_diffs: list[float] = []
        tb_sums: list[float] = []
        all_tb_fin = True
        for i in range(12):
            tb_i = tbuy_b[i]
            ts_i = tsell_b[i]
            if _isfinite(tb_i) and _isfinite(ts_i):
                tb_diffs.append(tb_i - ts_i)
                tb_sums.append(tb_i + ts_i)
            else:
                all_tb_fin = False
                break
        if all_tb_fin:
            p_imb_n = _fsum(tb_diffs)
            p_imb_d = _fsum(tb_sums)
            p_imb = p_imb_n / (p_imb_d + EPS)
        else:
            p_imb = _nan
    else:
        p_imb = _nan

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
        self._anchor_symbol_set: frozenset[str] = frozenset(self.anchor_symbols)
        self._unit_syms_and_idx: dict[str, tuple[tuple[str, int], ...]] = {
            uid: tuple(
                (s, self.sym_to_idx[s])
                for s in CANONICAL_UNIT_SPECS[uid]["symbols"]
                if s in self.sym_to_idx
            )
            for uid in self.units
        }
        default_step: list[float] = []
        default_minn: list[float] = []
        for sym in self.symbols:
            spec_s = DEFAULT_FILTER_SPECS.get(sym)
            if spec_s is None:
                default_step.append(0.001)
                default_minn.append(100.0)
            else:
                default_step.append(float(spec_s.get("step_size", spec_s.get("lot_step", Decimal("0.001")))))
                default_minn.append(float(spec_s.get("min_notional", Decimal("100"))))
        self._default_step_by_j: tuple[float, ...] = tuple(default_step)
        self._default_minn_by_j: tuple[float, ...] = tuple(default_minn)
        # Small bounded LRU cache of verified (enc_tuple, canonical_float_snapshot) per
        # (bar_count, last_end_ms) to skip full dec_buf / enc_buf on sequential bars without
        # leaking memory across long soaks or breaking cold checkpoint resumption.
        self._buf_cache: OrderedDict[
            tuple[int, int | None], dict[Any, tuple[tuple[str | None, ...], list[float]]]
        ] = OrderedDict()
        self._last_cache_key: tuple[int, int | None] | None = None

    def fresh_state_dict(self) -> dict[str, Any]:
        """Return a fresh mutable internal state dict prior to bar 0."""
        sym_bufs = {s: _empty_symbol_buffers() for s in self.symbols}
        unit_pos: dict[str, dict[str, dict[str, Any]]] = {}
        for uid in self.units:
            handler = self._sleeve_handlers[uid]
            unit_pos[uid] = {s: handler.new_position() for s, _ in self._unit_syms_and_idx[uid]}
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

    def _find_prev_cache_entry(
        self, bar_count: int
    ) -> dict[Any, tuple[tuple[str | None, ...], list[float]]] | None:
        if not self._buf_cache:
            return None
        last_k = self._last_cache_key
        if (
            last_k is not None
            and last_k in self._buf_cache
            and last_k[0] in (bar_count - 1, bar_count)
        ):
            return self._buf_cache[last_k]
        for k in reversed(self._buf_cache):
            if k[0] in (bar_count - 1, bar_count):
                return self._buf_cache[k]
        return None

    def serialize_state(self, st: Mapping[str, Any]) -> dict[str, Any]:
        """Serialize internal engine state into a 100% binary-float-free canonical dict."""
        bar_count = int(st["bar_count"])
        last_end_ms = st["last_end_ms"]
        prev_entry = self._find_prev_cache_entry(bar_count)
        new_entry: dict[Any, tuple[tuple[str | None, ...], list[float]]] = {}
        is_derisk = self.architecture == "regime_derisk"

        sym_out: dict[str, Any] = {}
        for s in self.symbols:
            b = st["sym"][s]
            sd: dict[str, Any] = {}
            for fname in _SYM_BUF_FIELDS:
                ck = ("sym", s, fname)
                enc_list, enc_tup, snap = _enc_buf_with_cache(
                    b[fname], prev_entry.get(ck) if prev_entry is not None else None
                )
                sd[fname] = enc_list
                new_entry[ck] = (enc_tup, snap)
            if is_derisk:
                ck_d = ("sym", s, "rv_derisk")
                enc_list, enc_tup, snap = _enc_buf_with_cache(
                    b["rv_derisk"], prev_entry.get(ck_d) if prev_entry is not None else None
                )
                sd["rv_derisk"] = enc_list
                new_entry[ck_d] = (enc_tup, snap)
            else:
                sd["rv_derisk"] = []
            sd["ffill_close"] = enc_float(b["ffill_close"])
            sd["prev_ffill_close"] = enc_float(b["prev_ffill_close"])
            sd["last_5m_open_ms"] = b["last_5m_open_ms"]
            sd["last_5m_close"] = enc_float(b["last_5m_close"])
            sym_out[s] = sd

        upos_out: dict[str, Any] = {}
        for uid in self.units:
            handler = self._sleeve_handlers[uid]
            upos_out[uid] = {
                s: handler.serialize_position(p) for s, p in sorted(st["unit_pos"][uid].items())
            }

        hp_out: dict[str, list[str | None]] = {}
        for uid in self.units:
            ck_hp = ("hp", uid)
            enc_list, enc_tup, snap = _enc_buf_with_cache(
                st["hp_buf"][uid], prev_entry.get(ck_hp) if prev_entry is not None else None
            )
            hp_out[uid] = enc_list
            new_entry[ck_hp] = (enc_tup, snap)

        if is_derisk:
            dr_out: dict[str, list[str | None]] = {}
            for s in self.anchor_symbols:
                ck_dr = ("dr", s)
                enc_list, enc_tup, snap = _enc_buf_with_cache(
                    st["derisk_ratio_buf"][s],
                    prev_entry.get(ck_dr) if prev_entry is not None else None,
                )
                dr_out[s] = enc_list
                new_entry[ck_dr] = (enc_tup, snap)
            dr_prev_out = {s: enc_float(st["derisk_prev_ratio_24"][s]) for s in self.anchor_symbols}
        else:
            dr_out = {}
            dr_prev_out = {}

        cache_key = (bar_count, last_end_ms)
        self._buf_cache[cache_key] = new_entry
        self._buf_cache.move_to_end(cache_key)
        while len(self._buf_cache) > _STATE_CACHE_MAX:
            self._buf_cache.popitem(last=False)
        self._last_cache_key = cache_key

        s2_out = {
            k: [[int(ms), enc_float(v)] for ms, v in st["s2_history"].get(k, ())]
            for k in REQUIRED_S2_SERIES_WAVE0
        }

        return {
            "schema": "SP2_ENGINE_STATE_V4",
            "bar_count": bar_count,
            "last_end_ms": last_end_ms,
            "sym": sym_out,
            "unit_pos": upos_out,
            "prev_sleeve_w": {uid: enc_buf(st["prev_sleeve_w"][uid]) for uid in self.units},
            "hp_buf": hp_out,
            "derisk_ratio_buf": dr_out,
            "derisk_prev_ratio_24": dr_prev_out,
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
        bar_count = require_exact_int(payload["bar_count"], "bar_count", minimum=0)
        raw_last_end = payload["last_end_ms"]
        last_end_ms = (
            None
            if raw_last_end is None
            else require_exact_int(raw_last_end, "last_end_ms", minimum=1)
        )

        cache_key = (bar_count, last_end_ms)
        cache_entry = self._buf_cache.get(cache_key)
        if cache_entry is not None:
            self._buf_cache.move_to_end(cache_key)
            self._last_cache_key = cache_key

        is_derisk = self.architecture == "regime_derisk"
        raw_sym = payload["sym"]
        sym_state: dict[str, dict[str, Any]] = {}
        for s in self.symbols:
            rs = raw_sym[s]
            raw_l5m = rs.get("last_5m_open_ms")
            sb: dict[str, Any] = {}
            for fname in _SYM_BUF_FIELDS:
                sb[fname] = _dec_buf_with_cache(
                    rs[fname], cache_entry.get(("sym", s, fname)) if cache_entry is not None else None
                )
            raw_rvd = rs.get("rv_derisk", ())
            sb["rv_derisk"] = _dec_buf_with_cache(
                raw_rvd,
                cache_entry.get(("sym", s, "rv_derisk"))
                if (cache_entry is not None and is_derisk)
                else None,
            )
            sb["ffill_close"] = dec_float(rs["ffill_close"])
            sb["prev_ffill_close"] = dec_float(rs["prev_ffill_close"])
            sb["last_5m_open_ms"] = (
                None
                if raw_l5m is None
                else require_exact_int(raw_l5m, f"sym[{s}].last_5m_open_ms", minimum=0)
            )
            sb["last_5m_close"] = dec_float(rs.get("last_5m_close"))
            sym_state[s] = sb

        raw_upos = payload["unit_pos"]
        unit_pos: dict[str, dict[str, dict[str, Any]]] = {}
        for uid in self.units:
            handler = self._sleeve_handlers[uid]
            unit_pos[uid] = {
                s: handler.deserialize_position(raw_upos[uid][s], uid, s)
                for s, _ in self._unit_syms_and_idx[uid]
            }

        prev_sleeve_w: dict[str, list[float]] = {}
        hp_buf: dict[str, list[float]] = {}
        n_sym = len(self.symbols)
        for uid in self.units:
            psw = dec_buf(payload["prev_sleeve_w"][uid])
            require_contract(
                len(psw) == n_sym and all(_isfinite(v) for v in psw),
                "INVALID_PREV_SLEEVE_W",
            )
            prev_sleeve_w[uid] = psw
            hp_buf[uid] = _dec_buf_with_cache(
                payload["hp_buf"][uid],
                cache_entry.get(("hp", uid)) if cache_entry is not None else None,
            )

        if is_derisk:
            derisk_ratio_buf = {
                s: _dec_buf_with_cache(
                    payload["derisk_ratio_buf"][s],
                    cache_entry.get(("dr", s)) if cache_entry is not None else None,
                )
                for s in self.anchor_symbols
            }
            derisk_prev_ratio_24 = {
                s: dec_float(payload["derisk_prev_ratio_24"][s]) for s in self.anchor_symbols
            }
        else:
            derisk_ratio_buf = {s: [] for s in self.anchor_symbols}
            derisk_prev_ratio_24 = {s: _nan for s in self.anchor_symbols}

        require_contract(type(payload["derisked"]) is bool, "INVALID_DERISKED_BOOL")
        held_db = dec_buf(payload["held_db"])
        held_exec = dec_buf(payload["held_exec"])
        require_contract(
            len(held_db) == n_sym and all(_isfinite(v) for v in held_db),
            "INVALID_HELD_DB_STATE",
        )
        require_contract(
            len(held_exec) == n_sym and all(_isfinite(v) for v in held_exec),
            "INVALID_HELD_EXEC_STATE",
        )
        raw_s2 = payload.get("s2_history") or {}
        s2_hist: dict[str, list[tuple[int, float]]] = {}
        for k in REQUIRED_S2_SERIES_WAVE0:
            entries: list[tuple[int, float]] = []
            for pair in raw_s2.get(k, ()):
                ms_i = require_exact_int(pair[0], f"s2_history[{k}].ms", minimum=0)
                val_f = dec_float(pair[1])
                require_contract(_isfinite(val_f), "NON_FINITE_S2_HISTORY", k)
                entries.append((ms_i, val_f))
            s2_hist[k] = entries

        return {
            "bar_count": bar_count,
            "last_end_ms": last_end_ms,
            "sym": sym_state,
            "unit_pos": unit_pos,
            "prev_sleeve_w": prev_sleeve_w,
            "hp_buf": hp_buf,
            "derisk_ratio_buf": derisk_ratio_buf,
            "derisk_prev_ratio_24": derisk_prev_ratio_24,
            "derisked": payload["derisked"],
            "held_db": held_db,
            "held_exec": held_exec,
            "last_target_weights": {s: str(payload["last_target_weights"][s]) for s in self.symbols},
            "last_close": {s: payload["last_close"][s] for s in self.symbols},
            "last_atr_24h": {s: payload["last_atr_24h"][s] for s in self.symbols},
            "s2_history": s2_hist,
        }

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
        close_row: list[float] = [_nan] * n_sym
        bret_row: list[float] = [0.0] * n_sym
        feats: dict[str, dict[str, Any]] = {}
        is_derisk = self.architecture == "regime_derisk"
        anchor_set = self._anchor_symbol_set
        for j, sym in enumerate(self.symbols):
            _, close_row[j], bret_row[j], feats[sym] = _update_symbol_features(
                sym=sym,
                obs=bars_by_sym.get(sym),
                b=st["sym"][sym],
                st=st,
                t_idx=t_idx,
                track_derisk=(is_derisk and sym in anchor_set),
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
                unit_pairs = self._unit_syms_and_idx[uid]
                handler = self._sleeve_handlers[uid]
                ctx = SleeveContext(
                    decision_ms=decision_ms,
                    n3_long_scale=n3_long_scale,
                    unit_sym_count=len(unit_pairs),
                )
                unit_pos_u = st["unit_pos"][uid]
                for sym, j in unit_pairs:
                    row[j] = handler.step_symbol(unit_pos_u[sym], feats[sym], ctx)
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
        if filter_specs is None:
            step_by_j: Sequence[float] = self._default_step_by_j
            minn_by_j: Sequence[float] = self._default_minn_by_j
        else:
            step_list: list[float] = []
            minn_list: list[float] = []
            for sym in self.symbols:
                spec_s = filter_specs.get(sym) or DEFAULT_FILTER_SPECS.get(sym)
                if spec_s is None:
                    step_list.append(0.001)
                    minn_list.append(100.0)
                else:
                    step_val = spec_s.get("step_size", spec_s.get("lot_step", Decimal("0.001")))
                    minn_val = spec_s.get("min_notional", Decimal("100"))
                    step_list.append(float(step_val))
                    minn_list.append(float(minn_val))
            step_by_j = step_list
            minn_by_j = minn_list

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
