"""Contracts, Round-1 read-only loaders, join-parity checks, and stream definitions for V1.5 Q1 path diagnostics."""

from __future__ import annotations

import gzip
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from .._common import D, ResearchError
from ..records import LookaheadError
from .market import DEV_CUTOFF_MS, DEV_START_MS
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST, ExecutionCostSpec
from .s2_h6_data import BAR as MS_5M
from .s2_h6_data import CLOCK as MS_4H
from .s2_h6_data import OUTAGE as OUTAGE_BARS
from .s2_h6_data import ROOT as H6_EVIDENCE_DIR
from .s2_h6_paths import ACTIONS as H6_ACTIONS
from .s2_mech_contracts import (
    DEFAULT_EVIDENCE_DIR as MECH_EVIDENCE_DIR,
)
from .s2_mech_contracts import (
    DEFAULT_INITIAL_CASH,
    DEFAULT_MAX_LEVERAGE,
    DEFAULT_RISK_FRACTION,
    DEFAULT_STOP_ATR_MULT,
    MECH_CONTRACT_VERSION,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    SUPPORTED_ASSETS,
    MechClockRow,
    enforce_dev_clock,
)
from .s2_mech_eval import _quantile_linear

PATH_CONTRACT_VERSION = "R22-S2-V15-PATH-v1"
DEFAULT_PATH_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-PATH-20261216")

PATH_HORIZONS_HOURS: tuple[int, ...] = (1, 2, 4, 8, 12, 24, 48)
STOP_BASELINE_HORIZONS: tuple[int, ...] = (12, 24)
SHIFT_DAYS: tuple[int, ...] = tuple(range(4, 42, 2))  # 19 intact full-day shifts: 4, 6, ..., 40 UTC days
CLOCKS_PER_DAY = 6  # 24H / 4H

BLOCK_DAYS_PRIMARY = 7
BLOCK_DAYS_WIDE = 14
BLOCK_MS_PRIMARY = BLOCK_DAYS_PRIMARY * MS_DAY
BLOCK_MS_WIDE = BLOCK_DAYS_WIDE * MS_DAY

V15_INITIAL_CAPITAL = DEFAULT_INITIAL_CASH  # 10,000 USDT
V15_RISK_FRACTION = DEFAULT_RISK_FRACTION  # 1% -> 100 USDT = 1 R
V15_RISK_BUDGET = V15_INITIAL_CAPITAL * V15_RISK_FRACTION  # 100 USDT
V15_MAX_LEVERAGE = DEFAULT_MAX_LEVERAGE  # 3.0x
V15_STOP_ATR_MULT = DEFAULT_STOP_ATR_MULT  # 1.5x ATR_4H(14)
V15_WIDE_STOP_ATR_MULT = D("2.0")  # Conditional equal-risk 2 ATR sensitivity
V15_CAPACITY_FRACTION = D("0.10")  # 10% of prior completed 5m bar volume

PRIMARY_COST: ExecutionCostSpec = ADVERSE_PROXY_COST
BASE_COST: ExecutionCostSpec = BASE_PROXY_COST

DispositionState = Literal[
    "ACTIVE_EXPLORE",
    "FEATURE_OR_INTERACTION_ONLY",
    "DEFERRED_OR_RETIRED",
]

# Reused verified H3 unstopped drift check from ADJUDICATION_V15.md (do NOT rerun or tune H3).
H3_REUSED_AUDIT: dict[str, Any] = {
    "stream_id": "H3_ETH_RECOVERY_V1",
    "asset": "ETHUSDT",
    "source": "ADJUDICATION_V15.md (Astra verified unstopped drift check; reused read-only, not rerun)",
    "active_origins": 311,
    "entry_basis": "open at decision + 5m; unstopped gross drift in reference-to-stop distances (R)",
    "gross_drift_by_horizon_r": {
        "1H": -0.037,
        "2H": -0.070,
        "4H": 0.003,
        "8H": 0.013,
        "12H": 0.009,
        "24H": -0.028,
        "48H": 0.292,
    },
    "weekly_se_by_horizon_r": {
        "12H": 0.114,
        "24H": 0.148,
        "48H": 0.226,
    },
    "median_48h_r": -0.170,
    "stub_2026_mean_48h_r": -0.423,
    "disposition": "DEFERRED_OR_RETIRED",
    "rationale": (
        "Retired from active tuning and account reruns per ADJUDICATION_V15.md; "
        "12H (+0.009 +/- 0.114 R) and 24H (-0.028 +/- 0.148 R) show no drift edge, "
        "and 48H (+0.292 +/- 0.226 R) is skewed by outliers (median -0.170 R, 2026 stub -0.423 R). "
        "Unpriced tail observation preserved."
    ),
}


@dataclass(frozen=True, slots=True)
class PathStreamSpec:
    """Metadata describing one directional stream screened in Q1."""

    stream_id: str
    family: str  # "M1", "M2", "M3", "H5"
    role: str  # "PRIMARY", "PEER", "DIAGNOSTIC"
    description: str
    is_m2: bool = False
    is_named_contrast: bool = False


PATH_STREAM_SPECS: tuple[PathStreamSpec, ...] = (
    PathStreamSpec(
        stream_id="M1_COMP_BO_GV",
        family="M1",
        role="PRIMARY",
        description="12-bar 4H close breakout conditioned on prior H5-A G-V compression (streak>=1).",
        is_named_contrast=True,
    ),
    PathStreamSpec(
        stream_id="M1_COMP_BO_Q40",
        family="M1",
        role="PRIMARY",
        description=(
            "12-bar 4H close breakout conditioned on strictly training-only 60th percentile "
            "prior compression score among 12-bar breakouts."
        ),
        is_named_contrast=True,
    ),
    PathStreamSpec(
        stream_id="M1_PEER_UNCOND_BO",
        family="M1",
        role="PEER",
        description="Unfiltered 12-bar 4H close breakout comparator.",
        is_named_contrast=True,
    ),
    PathStreamSpec(
        stream_id="M2_FADE_REJ",
        family="M2",
        role="PRIMARY",
        description="Fade extreme excursion (abs_exc>=2.0 ATR, range>=1.0 ATR) with bar-close rejection (>=0.50).",
        is_m2=True,
    ),
    PathStreamSpec(
        stream_id="M2_CONT_REJ",
        family="M2",
        role="PEER",
        description="Continuation on the exact identical rejected extreme-excursion events.",
        is_m2=True,
    ),
    PathStreamSpec(
        stream_id="M2_CONT_ALL_EXC",
        family="M2",
        role="DIAGNOSTIC",
        description="Continuation on all extreme-excursion events (abs_exc>=2.0 ATR, range>=1.0 ATR).",
        is_m2=True,
    ),
    PathStreamSpec(
        stream_id="M2_FADE_ALL_EXC",
        family="M2",
        role="DIAGNOSTIC",
        description="Fade on all extreme-excursion events (abs_exc>=2.0 ATR, range>=1.0 ATR).",
        is_m2=True,
    ),
    PathStreamSpec(
        stream_id="M3_DISLOC_FADE",
        family="M3",
        role="PRIMARY",
        description="Fade spot-perp basis/premium/released-funding dislocation (|composite_z|>=1.5).",
        is_named_contrast=True,
    ),
    PathStreamSpec(
        stream_id="M3_PEER_PRICE_FADE",
        family="M3",
        role="PEER",
        description="Matched price-only fade comparator (|perp_ema_stretch_zscore|>=1.5, zero spot/funding).",
        is_named_contrast=True,
    ),
)

BTC_H5_STREAM_SPECS: tuple[PathStreamSpec, ...] = (
    PathStreamSpec(
        stream_id="BTC_H5_SIGN_12H",
        family="H5",
        role="PRIMARY",
        description="Frozen Round-1 OOS BTCUSDT H5 12H directional sign: sign(pred_long_12H - pred_short_12H).",
        is_named_contrast=True,
    ),
    PathStreamSpec(
        stream_id="BTC_H5_SIGN_24H",
        family="H5",
        role="PRIMARY",
        description="Frozen Round-1 OOS BTCUSDT H5 24H directional sign: sign(pred_long_24H - pred_short_24H).",
        is_named_contrast=True,
    ),
)

STREAM_SPEC_BY_ID: dict[str, PathStreamSpec] = {
    spec.stream_id: spec for spec in (*PATH_STREAM_SPECS, *BTC_H5_STREAM_SPECS)
}


@dataclass(frozen=True)
class AssetInputs:
    """Joined read-only Round-1 inputs for one asset with verified parity."""

    asset: str
    tape: dict[str, np.ndarray]
    tape_path: Path | None
    mech_rows_all: tuple[MechClockRow, ...]
    mech_rows_oos: tuple[MechClockRow, ...]
    mech_meta: dict[str, Any]
    oos_times: np.ndarray  # int64 (N,)
    oos_years: np.ndarray  # int64 (N,)
    oos_tape_idx: np.ndarray  # int64 (N,) index i where tape["time"][i] == decision_ms
    h6_valid: np.ndarray | None  # bool (N,) from Round-1 H6 artifact if available
    frozen_h5_signs: dict[str, np.ndarray]  # int8 (N,) for BTCUSDT only
    join_audit: dict[str, Any]


def year_start_ms(year: int) -> int:
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * 1000


def load_h6_tape_readonly(
    asset: str,
    *,
    h6_dir: Path = H6_EVIDENCE_DIR,
) -> tuple[dict[str, np.ndarray], Path]:
    """Load the Round-1 H6 complete 5m tape strictly read-only without mutating caches."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")
    asset_cache = h6_dir / "cache" / asset
    candidates = sorted(asset_cache.glob("tape-*.npz"))
    if not candidates:
        raise ResearchError(f"Missing Round-1 H6 5m tape cache under {asset_cache}")
    tape_path = candidates[-1]
    with np.load(tape_path, allow_pickle=False) as fh:
        tape = {k: fh[k] for k in fh.files}
    if int(tape["time"][0]) < DEV_START_MS or int(tape["time"][-1]) + MS_5M > DEV_CUTOFF_MS:
        raise LookaheadError(f"Tape {tape_path} violates DEV window [{DEV_START_MS}, {DEV_CUTOFF_MS})")
    if not (np.diff(tape["time"]) == MS_5M).all():
        raise ResearchError(f"Tape {tape_path} is not a contiguous 5m grid")
    return tape, tape_path


def load_mech_features_readonly(
    asset: str,
    *,
    mech_dir: Path = MECH_EVIDENCE_DIR,
) -> tuple[tuple[MechClockRow, ...], dict[str, Any], Path]:
    """Load the Round-1 MECH causal 4H feature cache strictly read-only."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")
    cache_path = mech_dir / "cache" / f"features_{asset}_4h.json.gz"
    if not cache_path.is_file():
        raise ResearchError(f"Missing Round-1 MECH feature cache: {cache_path}")
    with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
        payload = json.load(fh)
    meta = dict(payload["meta"])
    if meta.get("contract_version") != MECH_CONTRACT_VERSION or meta.get("asset") != asset:
        raise ResearchError(f"MECH feature cache contract mismatch for {asset}: {meta}")
    rows = tuple(MechClockRow.from_cache_dict(r) for r in payload["rows"])
    for r in rows:
        enforce_dev_clock(r.decision_ms, name="mech_row.decision_ms")
    return rows, meta, cache_path


def load_h6_oos_readonly(
    asset: str,
    *,
    h6_dir: Path = H6_EVIDENCE_DIR,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, Path]:
    """Load Round-1 H6 OOS timestamps, validity mask, and (for BTC) frozen H5_net forecasts."""
    npz_path = h6_dir / f"{asset}_0h.npz"
    if not npz_path.is_file():
        raise ResearchError(f"Missing Round-1 H6 OOS artifact: {npz_path}")
    with np.load(npz_path, allow_pickle=False) as fh:
        times = np.asarray(fh["time"], dtype=np.int64)
        valid = np.asarray(fh["valid"], dtype=bool)
        h5_net = np.asarray(fh["H5_net"], dtype=np.float64) if asset == "BTCUSDT" else None
    if int(times[-1]) >= DEV_CUTOFF_MS:
        raise LookaheadError(f"H6 OOS artifact {npz_path} reaches Holdout cutoff")
    return times, valid, h5_net, npz_path


def extract_frozen_btc_h5_signs(h5_net: np.ndarray) -> dict[str, np.ndarray]:
    """Extract frozen OOS directional signs at 12H and 24H from Round-1 BTC H5_net predictions."""
    if h5_net.ndim != 2 or h5_net.shape[1] != len(H6_ACTIONS):
        raise ResearchError(f"Unexpected H5_net shape: {h5_net.shape}")
    out: dict[str, np.ndarray] = {}
    for h in STOP_BASELINE_HORIZONS:
        long_col = H6_ACTIONS.index((1, h))
        short_col = H6_ACTIONS.index((-1, h))
        diff = h5_net[:, long_col] - h5_net[:, short_col]
        if not np.isfinite(diff).all():
            raise ResearchError(f"Non-finite frozen BTC H5 forecast at {h}H")
        signs = np.where(diff > 0.0, 1, np.where(diff < 0.0, -1, 0)).astype(np.int8)
        out[f"BTC_H5_SIGN_{h}H"] = signs
    return out


def align_asset_inputs(
    asset: str,
    *,
    tape: dict[str, np.ndarray],
    mech_rows_all: Sequence[MechClockRow],
    mech_meta: Mapping[str, Any],
    h6_times: np.ndarray | None = None,
    h6_valid: np.ndarray | None = None,
    h6_h5_net: np.ndarray | None = None,
    tape_path: Path | None = None,
    mech_path: Path | None = None,
    h6_path: Path | None = None,
    close_atol: float = 1e-9,
) -> AssetInputs:
    """Join MECH causal rows with the 5m tape and H6 OOS clocks, asserting strict parity."""
    tape_times = np.asarray(tape["time"], dtype=np.int64)
    tape_closes = np.asarray(tape["close"], dtype=np.float64)
    n_tape = len(tape_times)
    max_h_bars = max(PATH_HORIZONS_HOURS) * 12

    # Verify every MECH row joins cleanly onto the 5m tape with exact prior close match.
    mech_by_ms: dict[int, MechClockRow] = {}
    for row in mech_rows_all:
        enforce_dev_clock(row.decision_ms, name="decision_ms")
        if row.decision_ms in mech_by_ms:
            raise ResearchError(f"Duplicate MECH clock {row.decision_ms} for {asset}")
        mech_by_ms[row.decision_ms] = row

    all_mech_times = np.array([r.decision_ms for r in mech_rows_all], dtype=np.int64)
    all_idx = np.searchsorted(tape_times, all_mech_times)
    if np.any(all_idx <= 0) or np.any(all_idx >= n_tape) or not np.array_equal(
        tape_times[all_idx], all_mech_times
    ):
        raise ResearchError(f"MECH clocks failed exact timestamp alignment with 5m tape for {asset}")
    all_mech_closes = np.array([float(r.perp_close) for r in mech_rows_all], dtype=np.float64)
    close_diffs = np.abs(tape_closes[all_idx - 1] - all_mech_closes)
    max_close_diff = float(np.max(close_diffs)) if len(close_diffs) else 0.0
    if max_close_diff > close_atol:
        raise ResearchError(
            f"Close join mismatch for {asset}: max_abs_diff={max_close_diff} > {close_atol}"
        )

    # Filter OOS calendar: 2023+ clocks whose 48H + entry + outage strictly resolve < DEV_CUTOFF_MS.
    oos_start = OOS_FOLD_STARTS_MS[0]
    if h6_times is not None:
        oos_times = np.asarray(h6_times, dtype=np.int64)
        missing = [int(t) for t in oos_times if int(t) not in mech_by_ms]
        if missing:
            raise ResearchError(
                f"H6 OOS clocks missing in MECH cache for {asset}: count={len(missing)}"
            )
    else:
        resolvable = (
            (all_mech_times >= oos_start)
            & (all_idx + 1 + max_h_bars + OUTAGE_BARS < n_tape)
            & (tape_times[np.minimum(all_idx + 1 + max_h_bars, n_tape - 1)] + MS_5M <= DEV_CUTOFF_MS)
        )
        oos_times = all_mech_times[resolvable]

    oos_rows = tuple(mech_by_ms[int(t)] for t in oos_times)
    oos_years = np.array([r.year for r in oos_rows], dtype=np.int64)
    oos_tape_idx = np.searchsorted(tape_times, oos_times).astype(np.int64)

    # Confirm strict < DEV_CUTOFF_MS resolution on every OOS clock up to 48H.
    if np.any(oos_tape_idx + 1 + max_h_bars >= n_tape):
        raise ResearchError(f"OOS 48H exit exceeds 5m tape bounds for {asset}")
    if int(tape_times[int(oos_tape_idx[-1]) + 1 + max_h_bars]) + MS_5M > DEV_CUTOFF_MS:
        raise LookaheadError(f"OOS 48H exit reaches Holdout cutoff for {asset}")

    # Verify each OOS fold is an exact intact full-UTC-day grid (multiple of 6 4H clocks).
    fold_counts: dict[str, int] = {}
    fold_days: dict[str, int] = {}
    for yr in OOS_FOLD_YEARS:
        yr_times = oos_times[oos_years == yr]
        cnt = len(yr_times)
        if cnt == 0:
            continue
        if cnt % CLOCKS_PER_DAY != 0:
            raise ResearchError(
                f"Fold {yr} for {asset} has {cnt} clocks (not intact full UTC days)"
            )
        if not (np.diff(yr_times) == MS_4H).all():
            raise ResearchError(f"Fold {yr} for {asset} has non-contiguous 4H clocks")
        if int(yr_times[0]) % MS_DAY != 0:
            raise ResearchError(f"Fold {yr} for {asset} does not start at 00:00 UTC")
        fold_counts[str(yr)] = cnt
        fold_days[str(yr)] = cnt // CLOCKS_PER_DAY

    frozen_h5: dict[str, np.ndarray] = {}
    if h6_h5_net is not None:
        if len(h6_h5_net) != len(oos_times):
            raise ResearchError(
                f"Frozen H5_net rows ({len(h6_h5_net)}) != OOS clocks ({len(oos_times)})"
            )
        frozen_h5 = extract_frozen_btc_h5_signs(h6_h5_net)

    join_audit = {
        "asset": asset,
        "contract_version": PATH_CONTRACT_VERSION,
        "mech_rows_total": len(mech_rows_all),
        "oos_clocks": len(oos_times),
        "oos_first_ms": int(oos_times[0]) if len(oos_times) else None,
        "oos_last_ms": int(oos_times[-1]) if len(oos_times) else None,
        "max_close_abs_diff": max_close_diff,
        "fold_clocks": fold_counts,
        "fold_full_utc_days": fold_days,
        "h6_valid_count": int(h6_valid.sum()) if h6_valid is not None else None,
        "h6_invalid_count": int((~h6_valid).sum()) if h6_valid is not None else None,
        "tape_path": str(tape_path) if tape_path is not None else None,
        "mech_cache_path": str(mech_path) if mech_path is not None else None,
        "h6_oos_path": str(h6_path) if h6_path is not None else None,
    }
    return AssetInputs(
        asset=asset,
        tape=tape,
        tape_path=tape_path,
        mech_rows_all=tuple(mech_rows_all),
        mech_rows_oos=oos_rows,
        mech_meta=dict(mech_meta),
        oos_times=oos_times,
        oos_years=oos_years,
        oos_tape_idx=oos_tape_idx,
        h6_valid=h6_valid,
        frozen_h5_signs=frozen_h5,
        join_audit=join_audit,
    )


def load_asset_inputs_readonly(
    asset: str,
    *,
    h6_dir: Path = H6_EVIDENCE_DIR,
    mech_dir: Path = MECH_EVIDENCE_DIR,
) -> AssetInputs:
    """Load and join all read-only Round-1 inputs for one asset."""
    tape, tape_path = load_h6_tape_readonly(asset, h6_dir=h6_dir)
    mech_rows, mech_meta, mech_path = load_mech_features_readonly(asset, mech_dir=mech_dir)
    h6_times, h6_valid, h6_h5_net, h6_path = load_h6_oos_readonly(asset, h6_dir=h6_dir)
    return align_asset_inputs(
        asset,
        tape=tape,
        mech_rows_all=mech_rows,
        mech_meta=mech_meta,
        h6_times=h6_times,
        h6_valid=h6_valid,
        h6_h5_net=h6_h5_net,
        tape_path=tape_path,
        mech_path=mech_path,
        h6_path=h6_path,
    )


def compute_q40_fold_thresholds(
    mech_rows_all: Sequence[MechClockRow],
    *,
    fold_years: Sequence[int] = OOS_FOLD_YEARS,
    fold_starts_ms: Sequence[int] = OOS_FOLD_STARTS_MS,
) -> tuple[dict[int, float | None], list[dict[str, Any]]]:
    """Compute strictly training-only 60th pct of prior compression among 12-bar breakouts.

    Each OOS fold year uses ONLY rows with ``decision_ms < fold_start_ms`` (zero future peeking).
    """
    thresholds: dict[int, float | None] = {}
    audit: list[dict[str, Any]] = []
    for yr, start_ms in zip(fold_years, fold_starts_ms, strict=True):
        scores = [
            float(r.features["m1_prior_comp_score"])
            for r in mech_rows_all
            if r.decision_ms < start_ms
            and r.features.get("m1_breakout_dir_12") in (-1.0, 1.0)
            and r.features.get("m1_prior_comp_score") is not None
            and math.isfinite(float(r.features["m1_prior_comp_score"]))
        ]
        q60 = _quantile_linear(scores, 0.60)
        thresholds[yr] = q60
        audit.append(
            {
                "fold_year": yr,
                "fold_start_ms": start_ms,
                "train_breakout_n": len(scores),
                "q60_threshold": q60,
            }
        )
    return thresholds, audit


def build_oos_stream_signals(
    inputs: AssetInputs,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Build strictly causal int8 OOS signal vectors ``{-1, 0, +1}`` for all Q1 streams."""
    q40_thresholds, q40_audit = compute_q40_fold_thresholds(inputs.mech_rows_all)
    n = len(inputs.mech_rows_oos)

    signals: dict[str, np.ndarray] = {
        spec.stream_id: np.zeros(n, dtype=np.int8) for spec in PATH_STREAM_SPECS
    }

    for idx, row in enumerate(inputs.mech_rows_oos):
        f = row.features
        yr = row.year
        q60 = q40_thresholds.get(yr)

        # M1: GV, Q40 (strictly training-only 60th pct), unfiltered 12-bar breakout
        bo12_raw = f.get("m1_breakout_dir_12")
        bo12 = int(bo12_raw) if bo12_raw in (-1.0, 1.0) else 0
        prior_comp = f.get("m1_prior_comp_active")
        prior_score = f.get("m1_prior_comp_score")

        signals["M1_PEER_UNCOND_BO"][idx] = bo12
        if bo12 != 0 and prior_comp == 1.0:
            signals["M1_COMP_BO_GV"][idx] = bo12
        if (
            bo12 != 0
            and q60 is not None
            and prior_score is not None
            and math.isfinite(float(prior_score))
            and float(prior_score) >= q60
        ):
            signals["M1_COMP_BO_Q40"][idx] = bo12

        # M2: Rejection fade and continuation on identical extreme-excursion events
        exc_raw = f.get("m2_excursion_dir")
        exc_dir = int(exc_raw) if exc_raw in (-1.0, 1.0) else 0
        abs_exc = f.get("m2_abs_excursion_atr")
        rng_z = f.get("m2_range_zscore_4h")
        rej_ratio = f.get("m2_rejection_ratio")

        is_exc = (
            exc_dir != 0
            and abs_exc is not None
            and rng_z is not None
            and float(abs_exc) >= 2.0
            and float(rng_z) >= 1.0
        )
        is_rej = is_exc and (rej_ratio is not None and float(rej_ratio) >= 0.50)
        if is_exc:
            signals["M2_CONT_ALL_EXC"][idx] = exc_dir
            signals["M2_FADE_ALL_EXC"][idx] = -exc_dir
        if is_rej:
            signals["M2_CONT_REJ"][idx] = exc_dir
            signals["M2_FADE_REJ"][idx] = -exc_dir

        # M3: Dislocation fade vs matched price-only fade comparator
        cz = f.get("m3_basis_funding_composite_z")
        pz = f.get("m3_perp_ema_stretch_zscore")
        if cz is not None and math.isfinite(float(cz)) and abs(float(cz)) >= 1.5:
            signals["M3_DISLOC_FADE"][idx] = -1 if float(cz) > 0.0 else 1
        if pz is not None and math.isfinite(float(pz)) and abs(float(pz)) >= 1.5:
            signals["M3_PEER_PRICE_FADE"][idx] = -1 if float(pz) > 0.0 else 1

    # Add frozen OOS BTC H5 signs (strictly read-only, zero refitting)
    for stream_id, arr in inputs.frozen_h5_signs.items():
        signals[stream_id] = np.asarray(arr, dtype=np.int8)

    meta = {
        "q40_calibration": q40_audit,
        "stream_active_counts": {
            sid: {
                "active": int(np.count_nonzero(sig)),
                "long": int(np.sum(sig == 1)),
                "short": int(np.sum(sig == -1)),
            }
            for sid, sig in signals.items()
        },
    }
    return signals, meta
