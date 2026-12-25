"""Entry signal streams, causal peers, and frozen OOS BTC H5 directions for V1.5-EXIT.

Reuses read-only Round-1 MECH feature caches and H6 OOS forecast artifacts strictly without
mutation or refitting, verifies exact timestamp & close join parity with the canonical V1.5
4H clock grid, and implements strictly causal expanding-fold selection for training-selected
X0 and constant peers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ResearchError
from .s2_mech_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    MS_4H,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    MechClockRow,
)
from .s2_mech_eval import _quantile_linear, generate_mechanism_actions
from .s2_mech_features import build_data03_mech_features, load_feature_cache
from .s2_v15_exec_contracts import (
    OOS_START_MS,
    READONLY_H6_EVIDENCE_DIR,
    READONLY_MECH_EVIDENCE_DIR,
    V15_ACTION_TO_IDX,
    V15_PURGE_MS,
    X0_12H,
    X0_24H,
    ExitPolicySpec,
)
from .s2_v15_exec_tape import ClockGrid4H, Tape5m


def _january_ms(year: int) -> int:
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * 1000


def load_readonly_mech_rows(
    asset: str,
    *,
    mech_evidence_dir: Path = READONLY_MECH_EVIDENCE_DIR,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
) -> tuple[tuple[MechClockRow, ...], str]:
    """Load MECH 4H feature rows strictly read-only (never mutating Round-1 evidence)."""
    cache_path = mech_evidence_dir / "cache" / f"features_{asset}_4h.json.gz"
    if cache_path.is_file():
        rows, meta = load_feature_cache(cache_path)
        if meta.get("asset") == asset and meta.get("manifest_sha256") == expected_manifest_sha256:
            return rows, str(cache_path)
    rows, _meta = build_data03_mech_features(
        asset,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    return rows, f"DATA03_COLD:{manifest_path}"


def load_frozen_btc_h5_directions(
    grid: ClockGrid4H,
    *,
    h6_evidence_dir: Path = READONLY_H6_EVIDENCE_DIR,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Load frozen OOS BTCUSDT H5 directions (12H & 24H) strictly read-only (zero refitting)."""
    if grid.asset != "BTCUSDT":
        raise ResearchError(f"Frozen H5 directions requested for {grid.asset}; contract specifies BTCUSDT")
    npz_path = h6_evidence_dir / f"BTCUSDT_{grid.shift_hours}h.npz"
    if not npz_path.is_file():
        raise ResearchError(f"Missing read-only H6 artifact: {npz_path}")

    with np.load(npz_path, allow_pickle=False) as fh:
        h6_time = np.asarray(fh["time"], dtype=np.int64)
        h5_net = np.asarray(fh["H5_net"], dtype=np.float64)

    # Exact timestamp join onto grid.time
    grid_pos = {int(t): idx for idx, t in enumerate(grid.time.tolist())}
    n = grid.n_clocks
    sign_12 = np.zeros(n, dtype=np.int8)
    sign_24 = np.zeros(n, dtype=np.int8)
    pos_12 = np.zeros(n, dtype=np.int8)
    pos_24 = np.zeros(n, dtype=np.int8)

    l12, s12 = V15_ACTION_TO_IDX["LONG_12H"], V15_ACTION_TO_IDX["SHORT_12H"]
    l24, s24 = V15_ACTION_TO_IDX["LONG_24H"], V15_ACTION_TO_IDX["SHORT_24H"]

    matched = 0
    for k in range(len(h6_time)):
        pos = grid_pos.get(int(h6_time[k]))
        if pos is None:
            raise ResearchError(f"H6 timestamp {int(h6_time[k])} missing from V1.5 ClockGrid4H")
        matched += 1
        d12 = h5_net[k, l12] - h5_net[k, s12]
        d24 = h5_net[k, l24] - h5_net[k, s24]
        sign_12[pos] = 1 if d12 > 0.0 else (-1 if d12 < 0.0 else 0)
        sign_24[pos] = 1 if d24 > 0.0 else (-1 if d24 < 0.0 else 0)
        if max(h5_net[k, l12], h5_net[k, s12]) > 0.0:
            pos_12[pos] = sign_12[pos]
        if max(h5_net[k, l24], h5_net[k, s24]) > 0.0:
            pos_24[pos] = sign_24[pos]

    meta = {
        "source_path": str(npz_path),
        "matched_oos_clocks": matched,
        "sign_12h_long": int((sign_12 == 1).sum()),
        "sign_12h_short": int((sign_12 == -1).sum()),
        "sign_24h_long": int((sign_24 == 1).sum()),
        "sign_24h_short": int((sign_24 == -1).sum()),
    }
    return {
        "BTC_H5_SIGN_12H": sign_12,
        "BTC_H5_SIGN_24H": sign_24,
        "BTC_H5_POS_12H": pos_12,
        "BTC_H5_POS_24H": pos_24,
    }, meta


def compute_momentum_24h_sides(tape: Tape5m, grid: ClockGrid4H) -> np.ndarray:
    """Strictly causal 24H price momentum direction: sign(close[t] - close[t - 24h])."""
    n = grid.n_clocks
    sides = np.zeros(n, dtype=np.int8)
    bars_24h = 24 * 12  # 288 5m bars
    for row in range(n):
        i = int(grid.bar_idx[row])
        sig_k = i - 1
        prev_k = sig_k - bars_24h
        if prev_k < 0:
            continue
        diff = float(tape.close[sig_k]) - float(tape.close[prev_k])
        if diff > 0.0:
            sides[row] = 1
        elif diff < 0.0:
            sides[row] = -1
    return sides


def compute_trailing_24h_vol(tape: Tape5m, grid: ClockGrid4H) -> np.ndarray:
    """Strictly causal trailing 24H realized volatility (288 5m log-returns std)."""
    log_c = np.log(tape.close)
    log_r = np.empty_like(log_c)
    log_r[0] = np.nan
    log_r[1:] = np.diff(log_c)

    # Fast O(M) rolling std via prefix sums
    win = 288
    csum = np.zeros(len(log_r) + 1, dtype=np.float64)
    csum2 = np.zeros(len(log_r) + 1, dtype=np.float64)
    valid_r = np.where(np.isfinite(log_r), log_r, 0.0)
    csum[1:] = np.cumsum(valid_r)
    csum2[1:] = np.cumsum(valid_r * valid_r)

    vol = np.full(grid.n_clocks, np.nan, dtype=np.float64)
    for row in range(grid.n_clocks):
        sig_k = int(grid.bar_idx[row]) - 1
        lo = sig_k - win + 1
        if lo < 1:
            continue
        s1 = csum[sig_k + 1] - csum[lo]
        s2 = csum2[sig_k + 1] - csum2[lo]
        var = max(0.0, (s2 - s1 * s1 / win) / (win - 1))
        vol[row] = float(np.sqrt(var * win))
    return vol


@dataclass(frozen=True)
class StreamBundle:
    """All aligned signal arrays, causal context features, and peer/horizon selections for one asset."""

    asset: str
    shift_hours: int
    streams: dict[str, np.ndarray]  # stream_id -> int8[N] in {-1, 0, +1}
    peer_map: dict[str, str | None]  # stream_id -> closest peer stream_id
    oos_only_streams: frozenset[str]
    train_selected_x0_horizon: dict[str, dict[int, int]]  # stream_id -> {fold_year: 12 or 24}
    constant_peer_by_fold: dict[int, tuple[int, int]]  # fold_year -> (side, horizon_hours)
    q40_inner_2022h2_sides: np.ndarray  # int8[N], strictly causal 2022 H2 Q40 fitted on 2022 H1
    trailing_24h_vol: np.ndarray  # float64[N]
    mech_features_by_name: dict[str, np.ndarray]  # selected causal features aligned to grid
    calibration_log: dict[str, Any]
    h5_meta: dict[str, Any] | None
    mech_source: str


def _select_best_x0_horizon_on_mask(
    sides: np.ndarray,
    mask: np.ndarray,
    x0_base_net_r: np.ndarray,
) -> tuple[int, dict[str, float]]:
    """Select 12H vs 24H strictly by mean BASE_PROXY net R per clock on ``mask`` (shorter on tie)."""
    idx = np.flatnonzero(mask)
    if not len(idx):
        return 12, {"12H": 0.0, "24H": 0.0, "n": 0}
    l12, s12 = V15_ACTION_TO_IDX["LONG_12H"], V15_ACTION_TO_IDX["SHORT_12H"]
    l24, s24 = V15_ACTION_TO_IDX["LONG_24H"], V15_ACTION_TO_IDX["SHORT_24H"]

    a12 = np.where(sides[idx] == 1, l12, np.where(sides[idx] == -1, s12, 0))
    a24 = np.where(sides[idx] == 1, l24, np.where(sides[idx] == -1, s24, 0))
    r12 = x0_base_net_r[idx, a12]
    r24 = x0_base_net_r[idx, a24]
    ok = np.isfinite(r12) & np.isfinite(r24)
    if not ok.any():
        return 12, {"12H": 0.0, "24H": 0.0, "n": 0}
    m12 = float(np.mean(r12[ok]))
    m24 = float(np.mean(r24[ok]))
    chosen = 24 if m24 > m12 else 12
    return chosen, {"12H": m12, "24H": m24, "n": int(ok.sum())}


def build_asset_streams(
    asset: str,
    tape: Tape5m,
    grid: ClockGrid4H,
    x0_arrays: dict[str, np.ndarray],
    *,
    mech_evidence_dir: Path = READONLY_MECH_EVIDENCE_DIR,
    h6_evidence_dir: Path = READONLY_H6_EVIDENCE_DIR,
) -> StreamBundle:
    """Assemble all V1.5-EXIT signal streams, peers, and strictly causal per-fold selections."""
    if grid.shift_hours != 0:
        raise ResearchError("Full MECH+H5 exit stream bundle operates on regular 0h 4H clock grid")

    mech_rows, mech_source = load_readonly_mech_rows(asset, mech_evidence_dir=mech_evidence_dir)
    if len(mech_rows) != grid.n_clocks:
        raise ResearchError(f"MECH rows ({len(mech_rows)}) != grid clocks ({grid.n_clocks})")
    for row_i, mr in enumerate(mech_rows):
        if mr.decision_ms != int(grid.time[row_i]) or mr.perp_close != grid.prior_close_dec[row_i]:
            raise ResearchError(f"Join parity mismatch between MECH and V1.5 grid at row {row_i}")

    mech_actions, cal_log = generate_mechanism_actions(mech_rows)
    n = grid.n_clocks
    t_arr = grid.time
    valid_x0 = x0_arrays["valid"]
    base_r = x0_arrays["base_net_r"]

    def _to_arr(action_map: dict[int, int]) -> np.ndarray:
        return np.asarray([int(action_map.get(int(t), 0)) for t in t_arr.tolist()], dtype=np.int8)

    streams: dict[str, np.ndarray] = {
        "M1_COMP_BO_GV": _to_arr(mech_actions["M1_COMP_BO_GV"]),
        "M1_COMP_BO_Q40": _to_arr(mech_actions["M1_COMP_BO_Q40"]),
        "M1_PEER_UNCOND_BO": _to_arr(mech_actions["M1_PEER_UNCOND_BO"]),
        "MOMENTUM_24H": compute_momentum_24h_sides(tape, grid),
    }
    peer_map: dict[str, str | None] = {
        "M1_COMP_BO_GV": "M1_PEER_UNCOND_BO",
        "M1_COMP_BO_Q40": "M1_PEER_UNCOND_BO",
        "M1_PEER_UNCOND_BO": None,
        "MOMENTUM_24H": None,
    }
    oos_only: set[str] = {"M1_COMP_BO_Q40"}
    h5_meta: dict[str, Any] | None = None

    if asset == "BTCUSDT":
        streams["M3_DISLOC_FADE"] = _to_arr(mech_actions["M3_DISLOC_FADE"])
        streams["M3_PEER_PRICE_FADE"] = _to_arr(mech_actions["M3_PEER_PRICE_FADE"])
        peer_map["M3_DISLOC_FADE"] = "M3_PEER_PRICE_FADE"
        peer_map["M3_PEER_PRICE_FADE"] = None

        h5_streams, h5_meta = load_frozen_btc_h5_directions(grid, h6_evidence_dir=h6_evidence_dir)
        streams["BTC_H5_SIGN_12H"] = h5_streams["BTC_H5_SIGN_12H"]
        streams["BTC_H5_SIGN_24H"] = h5_streams["BTC_H5_SIGN_24H"]
        peer_map["BTC_H5_SIGN_12H"] = "MOMENTUM_24H"
        peer_map["BTC_H5_SIGN_24H"] = "MOMENTUM_24H"
        oos_only.update({"BTC_H5_SIGN_12H", "BTC_H5_SIGN_24H"})

    # Strictly causal 2022 H2 inner Q40 sides (threshold fit ONLY on 2022 H1) for 2023 X0 horizon selection!
    h2_2022_start = int(datetime(2022, 7, 1, tzinfo=UTC).timestamp()) * 1000
    h1_scores = [
        float(r.features["m1_prior_comp_score"])
        for r in mech_rows
        if r.decision_ms < h2_2022_start
        and r.features.get("m1_breakout_dir_12") in (-1.0, 1.0)
        and r.features.get("m1_prior_comp_score") is not None
    ]
    q60_2022_h1 = _quantile_linear(h1_scores, 0.60)
    q40_inner_2022h2 = np.zeros(n, dtype=np.int8)
    for row_i, r in enumerate(mech_rows):
        if h2_2022_start <= r.decision_ms < OOS_START_MS and q60_2022_h1 is not None:
            bo = r.features.get("m1_breakout_dir_12")
            sc = r.features.get("m1_prior_comp_score")
            if bo in (-1.0, 1.0) and sc is not None and float(sc) >= q60_2022_h1:
                q40_inner_2022h2[row_i] = int(bo)

    # Expanding training-selected X0 horizon (12H vs 24H) strictly on mature training origins
    train_selected_h: dict[str, dict[int, int]] = {}
    horizon_sel_log: dict[str, dict[str, Any]] = {}
    for sid, s_arr in streams.items():
        if sid == "MOMENTUM_24H":
            train_selected_h[sid] = {yr: 12 for yr in OOS_FOLD_YEARS}
            continue
        per_yr: dict[int, int] = {}
        yr_log: dict[str, Any] = {}
        for yr, bnd in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True):
            mature_mask = valid_x0 & ((t_arr + V15_PURGE_MS) < bnd)
            if sid == "M1_COMP_BO_Q40":
                # Combine strictly causal 2022 H2 inner Q40 + prior OOS Q40 strictly < bnd - PURGE
                comb_sides = np.where(t_arr < OOS_START_MS, q40_inner_2022h2, s_arr)
                mature_q40 = mature_mask & (t_arr >= h2_2022_start)
                ch_h, diag = _select_best_x0_horizon_on_mask(comb_sides, mature_q40, base_r)
            elif sid in ("BTC_H5_SIGN_12H", "BTC_H5_SIGN_24H"):
                if yr == 2023:
                    # Frozen OOS H5 forecasts begin 2023-01-01 (no refit allowed); default to stream's horizon
                    ch_h = 12 if sid.endswith("12H") else 24
                    diag = {"note": "frozen_oos_starts_2023_default_nominal", "n": 0}
                else:
                    mature_oos = mature_mask & (t_arr >= OOS_START_MS)
                    ch_h, diag = _select_best_x0_horizon_on_mask(s_arr, mature_oos, base_r)
            else:
                ch_h, diag = _select_best_x0_horizon_on_mask(s_arr, mature_mask, base_r)
            per_yr[yr] = ch_h
            yr_log[str(yr)] = {"chosen_horizon": ch_h, **diag}
        train_selected_h[sid] = per_yr
        horizon_sel_log[sid] = yr_log

    # Constant L3 peer per expanding fold: best non-flat primary action {L12, L24, S12, S24} on mature train
    primary_cols = [
        (V15_ACTION_TO_IDX["LONG_12H"], (1, 12)),
        (V15_ACTION_TO_IDX["LONG_24H"], (1, 24)),
        (V15_ACTION_TO_IDX["SHORT_12H"], (-1, 12)),
        (V15_ACTION_TO_IDX["SHORT_24H"], (-1, 24)),
    ]
    constant_by_fold: dict[int, tuple[int, int]] = {}
    const_log: dict[str, Any] = {}
    for yr, bnd in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True):
        mature_mask = valid_x0 & ((t_arr + V15_PURGE_MS) < bnd)
        means = {
            spec: float(np.mean(base_r[mature_mask, col])) for col, spec in primary_cols
        }
        best_spec = max(means, key=lambda sp: (means[sp], -sp[1]))
        constant_by_fold[yr] = best_spec
        const_log[str(yr)] = {
            "chosen": f"{'LONG' if best_spec[0] > 0 else 'SHORT'}_{best_spec[1]}H",
            "train_means_r": {f"{'L' if s > 0 else 'S'}{h}": v for (s, h), v in means.items()},
        }

    # Extract causal context features for 2026 drawdown attribution
    feat_keys = (
        "m1_atr_4h_pct",
        "m1_prior_comp_score",
        "m1_breakout_dist_12_atr",
        "g_t_er_4h",
        "m1_range_expansion_4h",
    )
    mech_feat_arrs: dict[str, np.ndarray] = {}
    for fk in feat_keys:
        mech_feat_arrs[fk] = np.asarray(
            [
                float(r.features[fk]) if r.features.get(fk) is not None else np.nan
                for r in mech_rows
            ],
            dtype=np.float64,
        )

    cal_log_full = {
        **cal_log,
        "q60_2022_h1_for_2023_x0_sel": q60_2022_h1,
        "train_selected_x0_horizon": horizon_sel_log,
        "constant_peer": const_log,
    }
    return StreamBundle(
        asset=asset,
        shift_hours=grid.shift_hours,
        streams=streams,
        peer_map=peer_map,
        oos_only_streams=frozenset(oos_only),
        train_selected_x0_horizon=train_selected_h,
        constant_peer_by_fold=constant_by_fold,
        q40_inner_2022h2_sides=q40_inner_2022h2,
        trailing_24h_vol=compute_trailing_24h_vol(tape, grid),
        mech_features_by_name=mech_feat_arrs,
        calibration_log=cal_log_full,
        h5_meta=h5_meta,
        mech_source=mech_source,
    )


def exit_spec_for_train_selected_x0(
    fold_horizons: dict[int, int], decision_ms: int
) -> ExitPolicySpec:
    yr = datetime.fromtimestamp(decision_ms / 1000, UTC).year
    h = fold_horizons.get(yr, 12)
    return X0_24H if h == 24 else X0_12H


__all__ = [
    "StreamBundle",
    "build_asset_streams",
    "compute_momentum_24h_sides",
    "compute_trailing_24h_vol",
    "exit_spec_for_train_selected_x0",
    "load_frozen_btc_h5_directions",
    "load_readonly_mech_rows",
]
