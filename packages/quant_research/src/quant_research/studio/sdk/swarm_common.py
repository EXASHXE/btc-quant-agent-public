"""Shared strictly causal Swarm panel, S2 macro/exogenous, trigger, and param helpers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ..data.exogenous import (
    admit_exogenous_manifest,
    align_asof,
    resolve_exogenous_root,
    validate_daily_series,
)
from .causal_panel import (
    FORBIDDEN_EXEC_COLS,
    REQUIRED_CAUSAL_COLS,
    CausalMatrixPanel,
    build_causal_panel,
    compute_abc_features,
)
from .primitives import (
    distinct_daily_return,
    distinct_daily_sma,
    distinct_daily_sum,
    rolling_mean,
)

SWARM_R1_EXTRA_COLS: tuple[str, ...] = (
    "up_rv_5m",
    "dn_rv_5m",
    "spot_taker_buy_volume",
    "spot_taker_sell_volume",
    "spot_ready",
)


@dataclass(frozen=True)
class SwarmCausalPanel:
    """Strictly causal (T, S) matrices extending CausalMatrixPanel with spot/semivariance."""

    base: CausalMatrixPanel
    up_rv_5m: np.ndarray
    dn_rv_5m: np.ndarray
    spot_taker_buy_vol: np.ndarray
    spot_taker_sell_vol: np.ndarray
    spot_ready: np.ndarray

    @property
    def decision_ms(self) -> np.ndarray:
        return self.base.decision_ms

    @property
    def symbols(self) -> list[str]:
        return self.base.symbols

    @property
    def sym_to_idx(self) -> dict[str, int]:
        return self.base.sym_to_idx

    @property
    def tradable(self) -> np.ndarray:
        return self.base.tradable


_SWARM_PANEL_CACHE_MAXSIZE = 4
_ABC_FEATURES_CACHE_MAXSIZE = 4
_S2_TABLE_CACHE_MAXSIZE = 16
_S2_SMALL_FILE_BYTES = 65_536
_S2_RACY_GUARD_NS = 50_000_000
_ABC_RETAINED_KEYS: tuple[str, ...] = (
    "vol_7d",
    "rv_term_12",
    "gk_term_12",
    "rv12_pmin48",
    "gk12_pmin48",
    "clv12",
    "ret12",
    "er12",
    "a2_reg",
)

_SWARM_CACHE_LOCK = threading.RLock()
_SWARM_PANEL_CACHE: OrderedDict[str, SwarmCausalPanel] = OrderedDict()
_SWARM_PANEL_STATS: dict[str, int] = {"hits": 0, "misses": 0}
_ABC_FEATURES_CACHE: OrderedDict[str, Mapping[str, np.ndarray]] = OrderedDict()
_ABC_FEATURES_STATS: dict[str, int] = {"hits": 0, "misses": 0}
_S2_TABLE_CACHE: OrderedDict[tuple[Any, ...], pd.DataFrame] = OrderedDict()
_S2_TABLE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_swarm_panel_caches() -> None:
    """Clear bounded causal panel, ABC feature, and S2 table caches."""
    with _SWARM_CACHE_LOCK:
        _SWARM_PANEL_CACHE.clear()
        _SWARM_PANEL_STATS["hits"] = 0
        _SWARM_PANEL_STATS["misses"] = 0
        _ABC_FEATURES_CACHE.clear()
        _ABC_FEATURES_STATS["hits"] = 0
        _ABC_FEATURES_STATS["misses"] = 0
        _S2_TABLE_CACHE.clear()
        _S2_TABLE_STATS["hits"] = 0
        _S2_TABLE_STATS["misses"] = 0


def swarm_panel_cache_info() -> dict[str, dict[str, int]]:
    """Return cache hit/miss/occupancy counters for Swarm panel, ABC features, and S2 tables."""
    with _SWARM_CACHE_LOCK:
        return {
            "swarm_panel": {
                **_SWARM_PANEL_STATS,
                "currsize": len(_SWARM_PANEL_CACHE),
                "maxsize": _SWARM_PANEL_CACHE_MAXSIZE,
            },
            "abc_features": {
                **_ABC_FEATURES_STATS,
                "currsize": len(_ABC_FEATURES_CACHE),
                "maxsize": _ABC_FEATURES_CACHE_MAXSIZE,
            },
            "s2_tables": {
                **_S2_TABLE_STATS,
                "currsize": len(_S2_TABLE_CACHE),
                "maxsize": _S2_TABLE_CACHE_MAXSIZE,
            },
        }


def dataframe_content_fingerprint(
    df: pd.DataFrame,
    columns: Iterable[str] | None = None,
) -> str:
    """Compute a deterministic content digest over selected DataFrame columns (never id()-only)."""
    cols = list(df.columns) if columns is None else list(columns)
    h = hashlib.blake2b(digest_size=24)
    h.update(f"rows={len(df)};cols={cols}".encode())
    for col in cols:
        s = df[col]
        arr = s.to_numpy(copy=False)
        h.update(f"|{col}:{s.dtype}:{arr.shape}:".encode())
        if isinstance(arr, np.ndarray) and arr.dtype.kind in ("i", "u", "f", "b"):
            if not arr.flags.c_contiguous:
                arr = np.ascontiguousarray(arr)
            h.update(memoryview(arr).cast("B"))
        else:
            codes, uniques = pd.factorize(s, sort=False)
            if not codes.flags.c_contiguous:
                codes = np.ascontiguousarray(codes)
            h.update(memoryview(codes).cast("B"))
            h.update(
                repr(tuple((type(u).__name__, u) for u in uniques.tolist())).encode("utf-8")
            )
    return h.hexdigest()


def panel_content_fingerprint(panel_1h: pd.DataFrame) -> str:
    """Content digest over causal panel columns only (physically ignores forbidden exec columns)."""
    missing = [col for col in REQUIRED_CAUSAL_COLS if col not in panel_1h.columns]
    if missing:
        raise ValueError(f"reference panel missing required causal columns: {missing}")
    safe_cols = [
        col
        for col in (*REQUIRED_CAUSAL_COLS, *SWARM_R1_EXTRA_COLS)
        if col in panel_1h.columns and col not in FORBIDDEN_EXEC_COLS
    ]
    return dataframe_content_fingerprint(panel_1h, safe_cols)


def _file_sig_for_cache(path: Path) -> tuple[Any, ...]:
    """Return non-symlink file stat signature (plus content digest for small files)."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Unsafe or missing file: {path}")
    st = os.lstat(path)
    base = (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if st.st_size <= _S2_SMALL_FILE_BYTES:
        return (*base, hashlib.blake2b(path.read_bytes(), digest_size=16).digest())
    if (time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns)) < _S2_RACY_GUARD_NS:
        return (*base, hashlib.blake2b(path.read_bytes(), digest_size=16).digest())
    return base


def exogenous_input_fingerprint(
    *,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
    required_series: Iterable[str] = ("qqq", "stablecoin_supply", "btc_etf_net_flow_musd"),
) -> str:
    """Deterministic fingerprint for S2 exogenous inputs (in-memory DataFrames and/or disk root)."""
    h = hashlib.blake2b(digest_size=24)
    req = tuple(required_series)
    missing_from_mem: list[str] = []
    if exogenous_data is not None:
        h.update(b"mem:")
        for key in sorted(exogenous_data.keys()):
            h.update(f"{key}=".encode())
            h.update(dataframe_content_fingerprint(exogenous_data[key]).encode("ascii"))
            h.update(b";")
        missing_from_mem = [s for s in req if s not in exogenous_data]
    else:
        missing_from_mem = list(req)

    if exogenous_root is not None or missing_from_mem:
        try:
            root = resolve_exogenous_root(exogenous_root)
        except ValueError:
            h.update(f"root_unresolved:{exogenous_root!r}".encode())
        else:
            h.update(f"root:{root};".encode())
            mpath = root / "manifest.json"
            if mpath.is_file() and not mpath.is_symlink():
                h.update(repr(_file_sig_for_cache(mpath)).encode("utf-8"))
                try:
                    doc = json.loads(mpath.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    doc = {}
                series_map = doc.get("series", {}) if isinstance(doc, dict) else {}
                for name in sorted(missing_from_mem):
                    entry = series_map.get(name) if isinstance(series_map, dict) else None
                    fname = (
                        entry.get("filename")
                        if isinstance(entry, dict) and isinstance(entry.get("filename"), str)
                        else f"{name}.parquet"
                    )
                    p = root / fname
                    if p.is_file() and not p.is_symlink():
                        h.update(repr(_file_sig_for_cache(p)).encode("utf-8"))
    return h.hexdigest()


def _freeze_causal_panel(c: CausalMatrixPanel) -> CausalMatrixPanel:
    """Mark all numpy arrays in a CausalMatrixPanel read-only in place."""
    for arr in (
        c.decision_ms,
        c.open,
        c.high,
        c.low,
        c.close,
        c.quote_volume,
        c.taker_buy_vol,
        c.taker_sell_vol,
        c.rv_5m,
        c.gk_5m,
        c.prem_mean,
        c.funding_rate,
        c.tradable,
    ):
        arr.flags.writeable = False
    return c


def _copy_causal_panel(c: CausalMatrixPanel) -> CausalMatrixPanel:
    """Return a defensive writable copy of a CausalMatrixPanel."""
    return CausalMatrixPanel(
        decision_ms=c.decision_ms.copy(),
        symbols=list(c.symbols),
        sym_to_idx=dict(c.sym_to_idx),
        open=c.open.copy(),
        high=c.high.copy(),
        low=c.low.copy(),
        close=c.close.copy(),
        quote_volume=c.quote_volume.copy(),
        taker_buy_vol=c.taker_buy_vol.copy(),
        taker_sell_vol=c.taker_sell_vol.copy(),
        rv_5m=c.rv_5m.copy(),
        gk_5m=c.gk_5m.copy(),
        prem_mean=c.prem_mean.copy(),
        funding_rate=c.funding_rate.copy(),
        tradable=c.tradable.copy(),
    )


def _freeze_swarm_panel(sp: SwarmCausalPanel) -> SwarmCausalPanel:
    """Mark all numpy arrays in a SwarmCausalPanel read-only in place."""
    _freeze_causal_panel(sp.base)
    for arr in (
        sp.up_rv_5m,
        sp.dn_rv_5m,
        sp.spot_taker_buy_vol,
        sp.spot_taker_sell_vol,
        sp.spot_ready,
    ):
        arr.flags.writeable = False
    return sp


def _copy_swarm_panel(sp: SwarmCausalPanel) -> SwarmCausalPanel:
    """Return a defensive writable copy of a SwarmCausalPanel."""
    return SwarmCausalPanel(
        base=_copy_causal_panel(sp.base),
        up_rv_5m=sp.up_rv_5m.copy(),
        dn_rv_5m=sp.dn_rv_5m.copy(),
        spot_taker_buy_vol=sp.spot_taker_buy_vol.copy(),
        spot_taker_sell_vol=sp.spot_taker_sell_vol.copy(),
        spot_ready=sp.spot_ready.copy(),
    )


def _build_swarm_causal_panel_uncached(panel_1h: pd.DataFrame) -> SwarmCausalPanel:
    base = build_causal_panel(panel_1h)
    safe_cols = [c for c in panel_1h.columns if c not in FORBIDDEN_EXEC_COLS]
    df = panel_1h.loc[:, safe_cols]

    t_len, n_sym = base.close.shape
    t_idx = np.searchsorted(base.decision_ms, df["decision_ms"].to_numpy(dtype="int64"))
    s_idx = pd.Categorical(df["symbol"], categories=base.symbols).codes.astype("int64", copy=False)

    def _fmat(col: str) -> np.ndarray:
        arr = np.full((t_len, n_sym), np.nan, dtype="float64")
        if col in df.columns:
            arr[t_idx, s_idx] = df[col].to_numpy(dtype="float64")
        return arr

    def _bmat(col: str) -> np.ndarray:
        arr = np.zeros((t_len, n_sym), dtype=bool)
        if col in df.columns:
            arr[t_idx, s_idx] = df[col].fillna(False).to_numpy(dtype=bool)
        return arr

    spot_ready = _bmat("spot_ready") & base.tradable
    up_rv = _fmat("up_rv_5m")
    dn_rv = _fmat("dn_rv_5m")
    up_rv[~base.tradable] = np.nan
    dn_rv[~base.tradable] = np.nan

    stbuy = _fmat("spot_taker_buy_volume")
    stsell = _fmat("spot_taker_sell_volume")
    stbuy[~spot_ready] = np.nan
    stsell[~spot_ready] = np.nan

    return SwarmCausalPanel(
        base=base,
        up_rv_5m=up_rv,
        dn_rv_5m=dn_rv,
        spot_taker_buy_vol=stbuy,
        spot_taker_sell_vol=stsell,
        spot_ready=spot_ready,
    )


def _build_swarm_causal_panel_cached(
    panel_1h: pd.DataFrame,
    *,
    panel_fp: str | None = None,
) -> tuple[str, SwarmCausalPanel]:
    """Return (panel_fp, frozen_read_only_SwarmCausalPanel) from bounded content-addressed LRU."""
    fp = panel_content_fingerprint(panel_1h) if panel_fp is None else panel_fp
    with _SWARM_CACHE_LOCK:
        cached = _SWARM_PANEL_CACHE.get(fp)
        if cached is not None:
            _SWARM_PANEL_CACHE.move_to_end(fp)
            _SWARM_PANEL_STATS["hits"] += 1
            return fp, cached

    built = _freeze_swarm_panel(_build_swarm_causal_panel_uncached(panel_1h))
    with _SWARM_CACHE_LOCK:
        _SWARM_PANEL_STATS["misses"] += 1
        _SWARM_PANEL_CACHE[fp] = built
        _SWARM_PANEL_CACHE.move_to_end(fp)
        while len(_SWARM_PANEL_CACHE) > _SWARM_PANEL_CACHE_MAXSIZE:
            _SWARM_PANEL_CACHE.popitem(last=False)
    return fp, built


def _compute_abc_features_cached(
    panel_fp: str,
    c: CausalMatrixPanel,
) -> Mapping[str, np.ndarray]:
    """Return frozen read-only ABC causal features from bounded content-addressed LRU."""
    with _SWARM_CACHE_LOCK:
        cached = _ABC_FEATURES_CACHE.get(panel_fp)
        if cached is not None:
            _ABC_FEATURES_CACHE.move_to_end(panel_fp)
            _ABC_FEATURES_STATS["hits"] += 1
            return cached

    raw_feats = compute_abc_features(c)
    feats: dict[str, np.ndarray] = {}
    for k in _ABC_RETAINED_KEYS:
        arr = raw_feats[k]
        if k == "a2_reg":
            arr = arr.astype(np.int8, copy=False)
        arr.flags.writeable = False
        feats[k] = arr
    del raw_feats
    frozen_feats: Mapping[str, np.ndarray] = MappingProxyType(feats)
    with _SWARM_CACHE_LOCK:
        _ABC_FEATURES_STATS["misses"] += 1
        _ABC_FEATURES_CACHE[panel_fp] = frozen_feats
        _ABC_FEATURES_CACHE.move_to_end(panel_fp)
        while len(_ABC_FEATURES_CACHE) > _ABC_FEATURES_CACHE_MAXSIZE:
            _ABC_FEATURES_CACHE.popitem(last=False)
    return frozen_feats


def build_swarm_causal_panel(panel_1h: pd.DataFrame) -> SwarmCausalPanel:
    """Build strictly causal Swarm panel; physically ignores any forbidden future-fill columns."""
    _, frozen = _build_swarm_causal_panel_cached(panel_1h)
    return _copy_swarm_panel(frozen)


# =============================================================================
# S2 Exogenous Distinct-Daily-Close Loaders (Zero Weekend Overweighting)
# =============================================================================


def _load_s2_raw_table(
    name: str,
    *,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Load raw sorted daily S2 table (event_ms, available_ms, value) with cutoff checks."""
    if name in ("dxy", "macro_calendar"):
        raise ValueError(f"S2 series {name!r} is excluded in SWARM-R1")
    if exogenous_data is not None and name in exogenous_data:
        df = exogenous_data[name].copy()
        df = df.sort_values("available_ms", kind="mergesort").reset_index(drop=True)
        validate_daily_series(name, df)
        return df

    root = resolve_exogenous_root(exogenous_root)
    mpath = root / "manifest.json"
    if mpath.is_symlink() or not mpath.is_file():
        admit_exogenous_manifest(exogenous_root)
    m_sig = _file_sig_for_cache(mpath)
    cache_key_prefix = (name, str(root), m_sig)

    with _SWARM_CACHE_LOCK:
        # Check if we already validated this (name, root, manifest_sig) and verify series file sig.
        for k, cached_df in list(_S2_TABLE_CACHE.items()):
            if k[:3] == cache_key_prefix:
                series_path = Path(k[3])
                try:
                    cur_s_sig = _file_sig_for_cache(series_path)
                except ValueError:
                    break
                if cur_s_sig == k[4]:
                    _S2_TABLE_CACHE.move_to_end(k)
                    _S2_TABLE_STATS["hits"] += 1
                    return cached_df.copy(deep=True)
                break

    root, doc, _ = admit_exogenous_manifest(exogenous_root)
    series_map = doc.get("series", {})
    if name not in series_map or series_map[name].get("status") != "OK":
        raise ValueError(f"S2 series {name!r} unavailable in manifest")
    series_path = root / series_map[name]["filename"]
    s_sig = _file_sig_for_cache(series_path)
    df = pd.read_parquet(series_path)
    df = df.sort_values("available_ms", kind="mergesort").reset_index(drop=True)
    validate_daily_series(name, df)
    frozen_df = df.copy(deep=True)
    for col in frozen_df.columns:
        arr = frozen_df[col].to_numpy(copy=False)
        if isinstance(arr, np.ndarray):
            try:
                arr.flags.writeable = False
            except ValueError:
                pass

    full_key = (*cache_key_prefix, str(series_path), s_sig)
    with _SWARM_CACHE_LOCK:
        _S2_TABLE_STATS["misses"] += 1
        _S2_TABLE_CACHE[full_key] = frozen_df
        _S2_TABLE_CACHE.move_to_end(full_key)
        while len(_S2_TABLE_CACHE) > _S2_TABLE_CACHE_MAXSIZE:
            _S2_TABLE_CACHE.popitem(last=False)
    return df


def compute_s2_qqq_riskoff(
    decision_ms: np.ndarray,
    *,
    qqq_sma_days: int = 20,
    max_staleness_hours: float = 120.0,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> np.ndarray:
    """Causal QQQ < M-distinct-NYSE-close SMA risk-off mask (fail-closed False if stale)."""
    df = _load_s2_raw_table("qqq", exogenous_root=exogenous_root, exogenous_data=exogenous_data)
    avail = df["available_ms"].to_numpy(dtype=np.int64)
    vals = df["value"].to_numpy(dtype=np.float64)
    sma = distinct_daily_sma(vals, qqq_sma_days, available_ms=avail, max_gap_hours=120.0)

    v_al, _, m_val = align_asof(decision_ms, avail, vals, max_staleness_hours=max_staleness_hours)
    s_al, _, m_sma = align_asof(decision_ms, avail, sma, max_staleness_hours=max_staleness_hours)
    return m_val & m_sma & (v_al < s_al)


def compute_n3_01_macro_riskoff(
    decision_ms: np.ndarray,
    *,
    macro_lookback_days: int = 21,
    qqq_only: bool = False,
    use_etf: bool = True,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> np.ndarray:
    """Pure S2 dual QQQ + (Stablecoin | ETF) macro-liquidity risk-off boolean mask."""
    qqq_off = compute_s2_qqq_riskoff(
        decision_ms,
        qqq_sma_days=macro_lookback_days,
        max_staleness_hours=120.0,
        exogenous_root=exogenous_root,
        exogenous_data=exogenous_data,
    )
    if qqq_only:
        return qqq_off

    sc_df = _load_s2_raw_table(
        "stablecoin_supply", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    sc_avail = sc_df["available_ms"].to_numpy(dtype=np.int64)
    sc_vals = sc_df["value"].to_numpy(dtype=np.float64)
    sc_ret = distinct_daily_return(
        sc_vals, macro_lookback_days, available_ms=sc_avail, max_gap_hours=72.0
    )
    sc_al, _, sc_mask = align_asof(decision_ms, sc_avail, sc_ret, max_staleness_hours=72.0)
    sc_off = sc_mask & (sc_al < 0.0)

    if not use_etf:
        return qqq_off & sc_off

    etf_df = _load_s2_raw_table(
        "btc_etf_net_flow_musd", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    etf_avail = etf_df["available_ms"].to_numpy(dtype=np.int64)
    etf_vals = etf_df["value"].to_numpy(dtype=np.float64)
    etf_sum5 = distinct_daily_sum(etf_vals, 5, available_ms=etf_avail, max_gap_hours=120.0)
    etf_al, _, etf_mask = align_asof(decision_ms, etf_avail, etf_sum5, max_staleness_hours=120.0)
    # Fail-closed False prior to 5th ETF observation (2024-01-19 06:00 UTC)
    etf_outflow = etf_mask & (etf_al < 0.0)

    return qqq_off & (sc_off | etf_outflow)


def _make_n3_01_scale(
    decision_ms: np.ndarray, opts: dict[str, Any]
) -> np.ndarray | None:
    if opts.get("constant_long_scale") is not None:
        return np.full(len(decision_ms), float(opts["constant_long_scale"]), dtype="float64")
    riskoff = compute_n3_01_macro_riskoff(
        decision_ms,
        macro_lookback_days=opts["macro_lookback_days"],
        qqq_only=opts["qqq_only"],
        use_etf=opts["use_etf"],
        exogenous_root=opts.get("exogenous_root"),
        exogenous_data=opts.get("exogenous_data"),
    )
    sc = opts["riskoff_long_scale"]
    return np.where(riskoff, sc, 1.0)


# =============================================================================
# Type B Module Helpers: N1-05 (VETO & FULL)
# =============================================================================


def compute_n1_05_prem_pass(c: CausalMatrixPanel, prem_floor_bps: float = -5.0) -> np.ndarray:
    """Vectorized fail-open backwardation predicate: NaN or prem_24h > prem_floor_bps * 1e-4."""
    prem_24h = rolling_mean(c.prem_mean, 24, 12)
    return (~np.isfinite(prem_24h)) | (prem_24h > float(prem_floor_bps) * 1e-4)


def resolve_n1_05_params(
    host_hold_hours: int,
    host_trail_mult: float | None,
    *,
    mode: str = "VETO",
    prem_floor_bps: float = -5.0,
    short_exit_ratio: float = 0.65,
) -> tuple[bool, float, int, float | None]:
    """Validate N1-05 mode and compute (use_veto, prem_floor_bps, short_hold, short_trail).

    Fail-closed ValueError if FULL or COMPRESS_ONLY is invoked on a host with hold_hours < 96.
    """
    m = str(mode).upper()
    if m not in ("VETO", "FULL", "COMPRESS_ONLY"):
        raise ValueError(f"Unsupported N1-05 mode: {mode!r}")
    if m in ("FULL", "COMPRESS_ONLY") and int(host_hold_hours) < 96:
        raise ValueError(
            f"N1-05-{m} strictly requires host.hold_hours >= 96 (got {host_hold_hours})"
        )
    use_veto = m in ("VETO", "FULL")
    if m in ("FULL", "COMPRESS_ONLY"):
        r = float(short_exit_ratio)
        s_hold = round(int(host_hold_hours) * r)
        s_trail = (float(host_trail_mult) * r) if host_trail_mult is not None else None
    else:
        s_hold = int(host_hold_hours)
        s_trail = host_trail_mult
    return use_veto, float(prem_floor_bps), s_hold, s_trail


# =============================================================================
# Host Trigger Builders
# =============================================================================


def _a1r_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    quiet_a1 = (f["rv12_pmin48"] <= 0.78) | (f["gk12_pmin48"] <= 0.78)
    exp_a1 = (f["rv_term_12"] >= 1.15) & (f["gk_term_12"] >= 1.10)
    l_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] > 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] >= 0.50)
        & c.tradable
        & (f["a2_reg"] >= 0)
    )
    s_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] < 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] <= -0.50)
        & c.tradable
        & (f["a2_reg"] <= 0)
    )
    return l_a1, s_a1


def _sys_a1_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    quiet_a1 = (f["rv12_pmin48"] < 0.78) | (f["gk12_pmin48"] < 0.78)
    exp_a1 = (f["rv_term_12"] > 1.15) & (f["gk_term_12"] > 1.10)
    l_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] > 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] >= 0.50)
        & c.tradable
    )
    s_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] < 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] <= -0.50)
        & c.tradable
    )
    return l_a1, s_a1


def _s1_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    sq6 = (f["rv6_pmin24"] <= 0.78) & (f["rv_term_6_72"] >= 1.20)
    l_s1 = (
        sq6
        & (f["ret6"] > 0.0)
        & (f["clv6"] >= 0.45)
        & (f["taker_imb_6h"] > 0.04)
        & c.tradable
    )
    s_s1 = (
        sq6
        & (f["ret6"] < 0.0)
        & (f["clv6"] <= -0.45)
        & (f["taker_imb_6h"] < -0.04)
        & c.tradable
    )
    return l_s1, s_s1


# =============================================================================
# Shared Param Validation Helpers
# =============================================================================


def _finite_number(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def _validate_param_keys(name: str, params: Any) -> None:
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{name} params must be a dict with string keys")


__all__ = [
    "SWARM_R1_EXTRA_COLS",
    "SwarmCausalPanel",
    "_a1r_triggers",
    "_build_swarm_causal_panel_cached",
    "_compute_abc_features_cached",
    "_copy_causal_panel",
    "_copy_swarm_panel",
    "_finite_number",
    "_freeze_causal_panel",
    "_freeze_swarm_panel",
    "_load_s2_raw_table",
    "_make_n3_01_scale",
    "_s1_triggers",
    "_sys_a1_triggers",
    "_validate_param_keys",
    "build_swarm_causal_panel",
    "clear_swarm_panel_caches",
    "compute_n1_05_prem_pass",
    "compute_n3_01_macro_riskoff",
    "compute_s2_qqq_riskoff",
    "dataframe_content_fingerprint",
    "exogenous_input_fingerprint",
    "panel_content_fingerprint",
    "resolve_n1_05_params",
    "swarm_panel_cache_info",
]
