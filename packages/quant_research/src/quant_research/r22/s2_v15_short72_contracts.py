"""Contracts, duck-typed 72H exit specs, strict 74h10m calendar/purge, and causal streams for PKG-R22-V15-SHORT-EXT-72H.

All definitions are strictly additive and reuse existing V1.5 modules read-only under the
approved 2.5% NAV risk / 5.0x max leverage baseline (`V15_RISK_25_LEV_5`).
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, decimal
from .s2_mech_eval import generate_mechanism_actions
from .s2_v15_cont_contracts import oom_count
from .s2_v15_cont_model import QUARTERS
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    OOS_START_MS,
    READONLY_MECH_EVIDENCE_DIR,
    STUB_2026_START_MS,
    SUPPORTED_ASSETS,
    V15_ACTION_TO_IDX,
    V15_DEFAULT_STOP_ATR_MULT,
    V15_PURGE_MS,
    V15AssetPath,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_tape import ClockGrid4H, Tape5m, build_clock_grid_4h, load_dev_tape
from .s2_v15_exit_eval import CLOCKS_PER_DAY
from .s2_v15_exit_streams import compute_momentum_24h_sides, load_readonly_mech_rows
from .s2_v15_joint_cache import CACHE as JOINT_X3_CACHE_DIR
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    enforce_r5_host_env,
    peak_rss_mib,
)

SHORT72_CONTRACT_VERSION = "R22-V15-SHORT-EXT-72H-v1"
SHORT72_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-SHORT-EXT-72H-20261217")
SHORT72_SHARDS_DIR = SHORT72_EVIDENCE_DIR / "shards"
SHORT72_CONFIG: V15ExecutionConfig = V15_RISK_25_LEV_5

ASSETS: tuple[str, ...] = SUPPORTED_ASSETS  # ("ETHUSDT", "BTCUSDT", "SOLUSDT")
COSTS: tuple[str, ...] = ("BASE_PROXY", "ADVERSE_PROXY")
SIDES: tuple[int, ...] = (1, -1)

# Strict 72H-safe purge: 72h cap + 2h outage/settlement margin + 10m entry/exit latency = 74h10m
PURGE_72H_MS: int = 72 * MS_1H + 2 * MS_1H + 10 * MS_5M  # 269_400_000 ms

# Intact full-day OOS end for 72H cap: 2026-04-28T00:00:00Z exclusive
# Last OOS 4H clock = 2026-04-27T20:00:00Z (1_777_320_000_000 ms).
# 2026-04-27T20:00Z + 74h10m = 2026-04-30T22:10Z < 2026-05-01T00:00Z (Holdout strictly unread).
OOS_72H_FULL_DAY_END_EXCL_MS: int = int(datetime(2026, 4, 28, tzinfo=UTC).timestamp()) * 1000
LAST_OOS_72H_CLOCK_MS: int = OOS_72H_FULL_DAY_END_EXCL_MS - MS_4H
EXPECTED_OOS_72H_CLOCKS: int = 7278  # 2023(2190) + 2024(2196) + 2025(2190) + 2026(117d*6=702)

# Original 4H-clock entry families (evaluated across ETH, BTC, SOL independently)
ENTRY_FAMILIES: tuple[str, ...] = (
    "M1_COMP_BO_Q40",
    "M1_COMP_BO_GV",
    "M1_PEER_UNCOND_BO",
    "M2_CONT_REJ",
    "M2_FADE_REJ",
    "M3_DISLOC_FADE",
    "M3_PEER_PRICE_FADE",
)

ENTRY_PEER_MAP: MappingProxyType[str, str | None] = MappingProxyType(
    {
        "M1_COMP_BO_Q40": "M1_PEER_UNCOND_BO",
        "M1_COMP_BO_GV": "M1_PEER_UNCOND_BO",
        "M1_PEER_UNCOND_BO": None,
        "M2_CONT_REJ": None,
        "M2_FADE_REJ": "M2_CONT_REJ",
        "M3_DISLOC_FADE": "M3_PEER_PRICE_FADE",
        "M3_PEER_PRICE_FADE": None,
    }
)

PEER_CASH = "PEER:CASH"
PEER_MOM = "PEER:MOMENTUM_24H_12H"
PEER_CONST = "PEER:CONSTANT"
L3_PEERS: tuple[str, ...] = (PEER_CASH, PEER_MOM, PEER_CONST)

# Exit matrix: 5 matched 24H baselines vs 5 72H upper-cap exits (NO standalone 48H cap)
BASE_24H_EXITS: tuple[str, ...] = ("X0@12H", "X0@24H", "X1@24H", "X2@24H", "X3@24H")
EXT_72H_EXITS: tuple[str, ...] = ("X0@72H", "X1@72H", "X2@72H", "X3@72H", "X3_PROT@72H")
ALL_EXITS: tuple[str, ...] = BASE_24H_EXITS + EXT_72H_EXITS

MATCHED_24H_EXIT_MAP: MappingProxyType[str, str] = MappingProxyType(
    {
        "X0@72H": "X0@24H",
        "X1@72H": "X1@24H",
        "X2@72H": "X2@24H",
        "X3@72H": "X3@24H",
        "X3_PROT@72H": "X3@24H",
    }
)

# Existing V15-JOINT 24H reference champions per asset
# ETH tracks both the parsimony winner (Q40:X0@12H) and the highest-return 24H rule (Q40:X3@24H).
V15_JOINT_24H_REFS: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "ETHUSDT": ("M1_COMP_BO_Q40:X0@12H", "M1_COMP_BO_Q40:X3@24H"),
        "BTCUSDT": ("M1_COMP_BO_Q40:X3@24H",),
        "SOLUSDT": ("M1_COMP_BO_Q40:X3@24H",),
    }
)

# Minimum mandatory entry families for full 19-shift null checks across all exits per asset
MANDATORY_NULL_ENTRIES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "ETHUSDT": ("M1_COMP_BO_Q40", "M1_COMP_BO_GV", "M2_CONT_REJ", "M1_PEER_UNCOND_BO"),
        "BTCUSDT": (
            "M1_COMP_BO_Q40",
            "M1_COMP_BO_GV",
            "M2_CONT_REJ",
            "M1_PEER_UNCOND_BO",
            "M3_DISLOC_FADE",
        ),
        "SOLUSDT": ("M1_COMP_BO_Q40", "M1_COMP_BO_GV", "M2_CONT_REJ", "M1_PEER_UNCOND_BO"),
    }
)

ExtendedExitKind = Literal["X0", "X1", "X2", "X3", "X3_PROT"]
ALLOWED_EXTENDED_EXIT_KINDS: frozenset[str] = frozenset({"X0", "X1", "X2", "X3", "X3_PROT"})


_HALF = D("0.5")


@dataclass(frozen=True, slots=True)
class ExtendedExitPolicySpec:
    """Duck-typed exit policy spec compatible with unmodified ``s2_v15_exec_kernel.py``
    for ``X0/X1/X2/X3`` at arbitrary positive ``cap_hours`` (e.g. 24H and 72H), plus
    ``X3_PROT`` (asymmetric post-24H winner protection up to 72H cap).
    """

    kind: ExtendedExitKind
    cap_hours: int
    trail_atr_mult: Decimal = V15_DEFAULT_STOP_ATR_MULT
    x2_channel_bars_4h: int = 12
    x2_partial_fraction: Decimal = _HALF
    x3_checkpoints_hours: tuple[int, ...] = ()
    protect_after_hours: int = 24

    def __post_init__(self) -> None:
        if self.kind not in ALLOWED_EXTENDED_EXIT_KINDS:
            raise ResearchError(f"Unsupported extended exit kind: {self.kind!r}")
        if type(self.cap_hours) is not int or self.cap_hours <= 0:
            raise ResearchError(f"cap_hours must be positive int, got {self.cap_hours!r}")
        if decimal(self.trail_atr_mult) <= ZERO:
            raise ResearchError("trail_atr_mult must be positive")
        if type(self.x2_channel_bars_4h) is not int or self.x2_channel_bars_4h < 1:
            raise ResearchError("x2_channel_bars_4h must be int >= 1")
        if not ZERO < decimal(self.x2_partial_fraction) < D("1"):
            raise ResearchError("x2_partial_fraction must be in (0, 1)")
        if self.kind in ("X3", "X3_PROT"):
            cps = self.x3_checkpoints_hours
            if not cps:
                raise ResearchError(f"{self.kind} requires non-empty x3_checkpoints_hours")
            if tuple(sorted(set(cps))) != cps:
                raise ResearchError("x3_checkpoints_hours must be strictly increasing")
            if any(type(h) is not int or h <= 0 or h >= self.cap_hours or h % 4 != 0 for h in cps):
                raise ResearchError(
                    f"x3_checkpoints_hours must be positive multiples of 4 strictly < {self.cap_hours}"
                )
        if self.kind == "X3_PROT":
            if (
                type(self.protect_after_hours) is not int
                or not (0 < self.protect_after_hours < self.cap_hours)
            ):
                raise ResearchError(
                    f"X3_PROT protect_after_hours must be in (0, {self.cap_hours}), "
                    f"got {self.protect_after_hours!r}"
                )
            if self.protect_after_hours not in self.x3_checkpoints_hours:
                raise ResearchError(
                    f"X3_PROT requires protect_after_hours ({self.protect_after_hours}) "
                    "in x3_checkpoints_hours"
                )

    @property
    def label(self) -> str:
        return f"{self.kind}@{self.cap_hours}H"


X0_12H_EXT = ExtendedExitPolicySpec("X0", 12)
X0_24H_EXT = ExtendedExitPolicySpec("X0", 24)
X1_24H_EXT = ExtendedExitPolicySpec("X1", 24)
X2_24H_EXT = ExtendedExitPolicySpec("X2", 24)
X3_24H_EXT = ExtendedExitPolicySpec("X3", 24, x3_checkpoints_hours=tuple(range(4, 24, 4)))

X0_72H_EXT = ExtendedExitPolicySpec("X0", 72)
X1_72H_EXT = ExtendedExitPolicySpec("X1", 72)
X2_72H_EXT = ExtendedExitPolicySpec("X2", 72)
X3_72H_EXT = ExtendedExitPolicySpec("X3", 72, x3_checkpoints_hours=tuple(range(4, 72, 4)))
X3_PROT_72H_EXT = ExtendedExitPolicySpec(
    "X3_PROT",
    72,
    x3_checkpoints_hours=tuple(range(4, 72, 4)),
    protect_after_hours=24,
)

EXIT_SPECS: MappingProxyType[str, ExtendedExitPolicySpec] = MappingProxyType(
    {
        spec.label: spec
        for spec in (
            X0_12H_EXT,
            X0_24H_EXT,
            X1_24H_EXT,
            X2_24H_EXT,
            X3_24H_EXT,
            X0_72H_EXT,
            X1_72H_EXT,
            X2_72H_EXT,
            X3_72H_EXT,
            X3_PROT_72H_EXT,
        )
    }
)


def make_short72_paths(
    asset: str, *, config: V15ExecutionConfig = SHORT72_CONFIG
) -> tuple[V15AssetPath, V15AssetPath]:
    """Return paired (BASE_PROXY, ADVERSE_PROXY) asset paths under 2.5% NAV / 5x."""
    return (
        make_v15_path(asset, cost=BASE_PROXY_COST, config=config),
        make_v15_path(asset, cost=ADVERSE_PROXY_COST, config=config),
    )


def oos_72h_calendar_mask(times_ms: np.ndarray) -> np.ndarray:
    """Validate and return the exact 72H-safe intact-day OOS clock mask.

    Enforces:
      - Exact 7,278 4H UTC clocks: 2023-01-01T00:00Z .. 2026-04-27T20:00Z inclusive
      - Every OOS fold year (2023/2024/2025/2026) has an exact multiple of 6 clocks (full UTC days)
      - Every admitted clock satisfies ``t + PURGE_72H_MS < DEV_CUTOFF_MS`` (strictly < 2026-05-01Z)
    """
    t = np.asarray(times_ms, dtype=np.int64)
    mask = (t >= OOS_START_MS) & (t < OOS_72H_FULL_DAY_END_EXCL_MS)
    expected = np.arange(OOS_START_MS, OOS_72H_FULL_DAY_END_EXCL_MS, MS_4H, dtype=np.int64)
    if (
        len(expected) != EXPECTED_OOS_72H_CLOCKS
        or int(expected[-1]) != LAST_OOS_72H_CLOCK_MS
        or PURGE_72H_MS != 269_400_000
        or not np.array_equal(t[mask], expected)
    ):
        raise ResearchError("Incomplete, shifted, or non-canonical 72H-safe OOS DEV calendar")
    if np.any(t[mask] + PURGE_72H_MS >= DEV_CUTOFF_MS):
        raise ResearchError("72H Holdout purge violation: admitted clock reaches 2026-05-01Z")
    # Verify every fold year has exact full UTC days for intact-day 19-shift circular nulls
    oos_t = t[mask]
    fold_bounds = (*OOS_FOLD_STARTS_MS, OOS_72H_FULL_DAY_END_EXCL_MS)
    for yr, (lo, hi) in zip(OOS_FOLD_YEARS, pairwise(fold_bounds), strict=True):
        cnt = int(((oos_t >= lo) & (oos_t < hi)).sum())
        if cnt == 0 or cnt % CLOCKS_PER_DAY != 0:
            raise ResearchError(f"Fold {yr} has {cnt} clocks (not a positive full-day multiple of 6)")
    return mask


def compute_q40_sides_causal(
    times_ms: np.ndarray,
    comp_score: np.ndarray,
    bo_sides: np.ndarray,
    *,
    purge_ms: int = PURGE_72H_MS,
) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """Compute strictly causal expanding-window M1_COMP_BO_Q40 sides matching V15-JOINT.

    Follows ``s2_v15_joint_model.q40_sides`` fold schedule (Q2 2022 seeded on mature Q1,
    H2 2022 on mature H1, then annual resets at 2023/2024/2025/2026) with strict
    ``t + purge_ms <= boundary`` maturity purge.
    """
    t = np.asarray(times_ms, dtype=np.int64)
    score = np.asarray(comp_score, dtype=np.float64)
    bo = np.asarray(bo_sides, dtype=np.int8)
    result = np.zeros_like(bo)
    audit: list[dict[str, Any]] = []
    bounds = (QUARTERS[0] - 91 * MS_DAY, QUARTERS[0], *OOS_FOLD_STARTS_MS, DEV_CUTOFF_MS)
    for start, end in pairwise(bounds):
        train = (t + purge_ms <= start) & (bo != 0) & np.isfinite(score)
        if not train.any():
            raise ResearchError(f"Empty Q40 training set before boundary {start}")
        threshold = float(np.quantile(score[train], 0.6))
        use = (t >= start) & (t < end) & (bo != 0) & np.isfinite(score) & (score >= threshold)
        result[use] = bo[use]
        last_train_ms = int(t[train].max())
        if last_train_ms + purge_ms > start:
            raise ResearchError(f"Q40 causal purge violation at boundary {start}")
        audit.append(
            {
                "boundary_ms": int(start),
                "boundary_utc": datetime.fromtimestamp(start / 1000, UTC).isoformat(),
                "last_train_ms": last_train_ms,
                "purge_ms": int(purge_ms),
                "q60_threshold": threshold,
                "train_n": int(train.sum()),
                "active_in_fold": int((result[(t >= start) & (t < end)] != 0).sum()),
            }
        )
    return result, audit


@dataclass(frozen=True)
class Short72AssetInputs:
    """Loaded read-only DEV tape, 4H clock grid, entry streams, peers, and verified 24H caches."""

    asset: str
    tape: Tape5m
    tape_source: str
    grid: ClockGrid4H
    mech_source: str
    oos_mask: np.ndarray
    oos_rows: np.ndarray
    entry_streams: dict[str, np.ndarray]  # ENTRY_FAMILIES -> int8[N]
    momentum_sides: np.ndarray  # int8[N]
    constant_peer_by_fold: dict[int, tuple[int, int]]  # fold_year -> (side, horizon_hours)
    x0_cache: dict[str, np.ndarray]
    x0_cache_sha256: str
    x3_24h_cache: dict[str, np.ndarray]
    x3_24h_cache_sha256: str
    q40_audit: list[dict[str, Any]]
    q40_oos_diffs_vs_joint_50h: int
    constant_peer_log: dict[str, Any]
    mark_gap_72h_flag: np.ndarray  # bool[N], True iff any 5m bar in [i-1, min(end, i+72h+2h)] lacks mark


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_short72_asset_inputs(
    asset: str,
    *,
    risk_cache_dir: Path = RISK_REVAL_CACHE_DIR,
    joint_x3_cache_dir: Path = JOINT_X3_CACHE_DIR,
    mech_evidence_dir: Path = READONLY_MECH_EVIDENCE_DIR,
) -> Short72AssetInputs:
    """Load strictly read-only DEV tape, 4H grid, MECH entry streams, and verified 2.5%/5x caches."""
    if asset not in ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")

    # 1) Load and verify read-only 2.5%/5x X0(12H, 24H) cache
    x0_path = risk_cache_dir / f"{asset}_0h.npz"
    x0_meta_path = risk_cache_dir / f"{asset}_0h_meta.json"
    x0_meta = json.loads(x0_meta_path.read_text(encoding="utf-8"))
    x0_sha = sha256_file(x0_path)
    if x0_meta.get("config") != SHORT72_CONFIG.as_dict() or x0_meta.get("sha256") != x0_sha:
        raise ResearchError(f"Unverified 2.5%/5x X0 cache for {asset}: {x0_path}")
    with np.load(x0_path, allow_pickle=False) as fh:
        x0_cache = {k: fh[k] for k in fh.files}

    # 2) Load and verify read-only 2.5%/5x X3@24H cache from V15-JOINT
    x3_path = joint_x3_cache_dir / f"{asset}_x3_0h.npz"
    x3_meta_path = joint_x3_cache_dir / f"{asset}_x3_0h_meta.json"
    x3_meta = json.loads(x3_meta_path.read_text(encoding="utf-8"))
    x3_sha = sha256_file(x3_path)
    if (
        x3_meta.get("config") != SHORT72_CONFIG.as_dict()
        or x3_meta.get("sha256") != x3_sha
        or x3_meta.get("x0_sha256") != x0_sha
    ):
        raise ResearchError(f"Unverified 2.5%/5x X3@24H cache for {asset}: {x3_path}")
    with np.load(x3_path, allow_pickle=False) as fh:
        x3_cache = {k: fh[k] for k in fh.files}

    # 3) Load DEV tape & build 4H clock grid; assert exact alignment with both caches
    tape, tape_source = load_dev_tape(asset)
    grid = build_clock_grid_4h(tape, shift_hours=0)
    for label, cache in (("X0", x0_cache), ("X3@24H", x3_cache)):
        if not np.array_equal(cache["time"], grid.time) or not np.array_equal(
            cache["prior_close"], grid.prior_close
        ):
            raise ResearchError(f"{label} cache misaligned with ClockGrid4H for {asset}")

    oos_mask = oos_72h_calendar_mask(grid.time)
    oos_rows = np.flatnonzero(oos_mask)

    # 4) Load read-only MECH 4H feature rows and assert exact join parity
    mech_rows, mech_source = load_readonly_mech_rows(asset, mech_evidence_dir=mech_evidence_dir)
    if len(mech_rows) != grid.n_clocks:
        raise ResearchError(f"MECH rows ({len(mech_rows)}) != grid clocks ({grid.n_clocks})")
    for row_i, mr in enumerate(mech_rows):
        if mr.decision_ms != int(grid.time[row_i]) or mr.perp_close != grid.prior_close_dec[row_i]:
            raise ResearchError(f"MECH/grid join mismatch on {asset} at row {row_i}")

    mech_actions, _ = generate_mechanism_actions(mech_rows)
    t_list = grid.time.tolist()

    def _to_arr(action_map: dict[int, int]) -> np.ndarray:
        return np.asarray([int(action_map.get(int(ts), 0)) for ts in t_list], dtype=np.int8)

    bo_arr = _to_arr(mech_actions["M1_PEER_UNCOND_BO"])
    comp_arr = np.asarray(
        [
            float(r.features["m1_prior_comp_score"])
            if r.features.get("m1_prior_comp_score") is not None
            else np.nan
            for r in mech_rows
        ],
        dtype=np.float64,
    )
    q40_72h, q40_audit = compute_q40_sides_causal(
        grid.time, comp_arr, bo_arr, purge_ms=PURGE_72H_MS
    )
    q40_joint_50h, _ = compute_q40_sides_causal(
        grid.time, comp_arr, bo_arr, purge_ms=V15_PURGE_MS
    )
    q40_oos_diffs = int((q40_72h[oos_mask] != q40_joint_50h[oos_mask]).sum())

    entry_streams: dict[str, np.ndarray] = {
        "M1_COMP_BO_Q40": q40_72h,
        "M1_COMP_BO_GV": _to_arr(mech_actions["M1_COMP_BO_GV"]),
        "M1_PEER_UNCOND_BO": bo_arr,
        "M2_CONT_REJ": _to_arr(mech_actions["M2_CONT_REJ"]),
        "M2_FADE_REJ": _to_arr(mech_actions["M2_FADE_REJ"]),
        "M3_DISLOC_FADE": _to_arr(mech_actions["M3_DISLOC_FADE"]),
        "M3_PEER_PRICE_FADE": _to_arr(mech_actions["M3_PEER_PRICE_FADE"]),
    }
    momentum_sides = compute_momentum_24h_sides(tape, grid)

    # 5) Strictly 72H-purged expanding-fold CONSTANT peer over {L12, L24, S12, S24}
    primary_cols = (
        (V15_ACTION_TO_IDX["LONG_12H"], (1, 12)),
        (V15_ACTION_TO_IDX["LONG_24H"], (1, 24)),
        (V15_ACTION_TO_IDX["SHORT_12H"], (-1, 12)),
        (V15_ACTION_TO_IDX["SHORT_24H"], (-1, 24)),
    )
    valid_x0 = x0_cache["valid"]
    base_r_x0 = x0_cache["base_net_r"]
    constant_by_fold: dict[int, tuple[int, int]] = {}
    const_log: dict[str, Any] = {}
    for yr, bnd in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True):
        mature = valid_x0 & ((grid.time + PURGE_72H_MS) <= bnd)
        if not mature.any():
            raise ResearchError(f"Empty mature train set for constant peer on {asset} {yr}")
        means = {spec: float(np.mean(base_r_x0[mature, col])) for col, spec in primary_cols}
        best_spec = max(means, key=lambda sp: (means[sp], -sp[1]))
        constant_by_fold[yr] = best_spec
        const_log[str(yr)] = {
            "chosen": f"{'LONG' if best_spec[0] > 0 else 'SHORT'}_{best_spec[1]}H",
            "train_n": int(mature.sum()),
            "last_train_ms": int(grid.time[mature].max()),
            "train_means_r": {f"{'L' if s > 0 else 'S'}{h}": v for (s, h), v in means.items()},
        }

    # 6) Precompute exact 72H-window mark-gap flag per clock (for SOL Nov 2023 gap-free sensitivity)
    max_72h_bars = 72 * 12 + 24  # 72H cap + 2H residual buffer
    mark_gap_72h = np.zeros(grid.n_clocks, dtype=bool)
    for row_i in range(grid.n_clocks):
        i = int(grid.bar_idx[row_i])
        win_end = min(tape.n_bars - 1, i + max_72h_bars)
        mark_gap_72h[row_i] = tape.has_mark_gap_bars(i - 1, win_end)

    return Short72AssetInputs(
        asset=asset,
        tape=tape,
        tape_source=tape_source,
        grid=grid,
        mech_source=mech_source,
        oos_mask=oos_mask,
        oos_rows=oos_rows,
        entry_streams=entry_streams,
        momentum_sides=momentum_sides,
        constant_peer_by_fold=constant_by_fold,
        x0_cache=x0_cache,
        x0_cache_sha256=x0_sha,
        x3_24h_cache=x3_cache,
        x3_24h_cache_sha256=x3_sha,
        q40_audit=q40_audit,
        q40_oos_diffs_vs_joint_50h=q40_oos_diffs,
        constant_peer_log=const_log,
        mark_gap_72h_flag=mark_gap_72h,
    )


def begin_shard() -> tuple[float, int, float | None]:
    """Enforce R5 host guard and snapshot start time, OOM count, and MemAvailable."""
    enforce_r5_host_env()
    mem = check_host_memory()
    SHORT72_SHARDS_DIR.mkdir(parents=True, exist_ok=True)
    return time.monotonic(), oom_count(), mem


def finish_shard(start: tuple[float, int, float | None]) -> dict[str, Any]:
    """Record shard runtime, peak RSS, available memory, and assert OOM delta == 0."""
    t0, oom0, mem0 = start
    oom_delta = oom_count() - oom0
    stats = {
        "runtime_s": round(time.monotonic() - t0, 2),
        "oom_kill_delta": int(oom_delta),
        "peak_rss_mib": peak_rss_mib(),
        "start_available_mib": mem0,
        "end_available_mib": check_host_memory(),
    }
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during shard execution: {stats}")
    return stats


__all__ = [
    "ALLOWED_EXTENDED_EXIT_KINDS",
    "ALL_EXITS",
    "ASSETS",
    "BASE_24H_EXITS",
    "COSTS",
    "ENTRY_FAMILIES",
    "ENTRY_PEER_MAP",
    "EXIT_SPECS",
    "EXPECTED_OOS_72H_CLOCKS",
    "EXT_72H_EXITS",
    "L3_PEERS",
    "LAST_OOS_72H_CLOCK_MS",
    "MANDATORY_NULL_ENTRIES",
    "MATCHED_24H_EXIT_MAP",
    "OOS_72H_FULL_DAY_END_EXCL_MS",
    "OOS_START_MS",
    "PEER_CASH",
    "PEER_CONST",
    "PEER_MOM",
    "PURGE_72H_MS",
    "SHORT72_CONFIG",
    "SHORT72_CONTRACT_VERSION",
    "SHORT72_EVIDENCE_DIR",
    "SHORT72_SHARDS_DIR",
    "SIDES",
    "STUB_2026_START_MS",
    "V15_JOINT_24H_REFS",
    "X0_12H_EXT",
    "X0_24H_EXT",
    "X0_72H_EXT",
    "X1_24H_EXT",
    "X1_72H_EXT",
    "X2_24H_EXT",
    "X2_72H_EXT",
    "X3_24H_EXT",
    "X3_72H_EXT",
    "X3_PROT_72H_EXT",
    "ExtendedExitKind",
    "ExtendedExitPolicySpec",
    "Short72AssetInputs",
    "begin_shard",
    "compute_q40_sides_causal",
    "finish_shard",
    "load_short72_asset_inputs",
    "make_short72_paths",
    "oos_72h_calendar_mask",
    "sha256_file",
]
