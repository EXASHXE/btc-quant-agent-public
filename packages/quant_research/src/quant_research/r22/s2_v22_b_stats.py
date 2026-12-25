"""Shared paired moving-block bootstrap, simultaneous max-|t| bounds, and trial ledger for R2.2 B-Alpha.

Implements S2_HYBRID_ML_PLAN.md §2 & §4 statistical contract:
  - Origin-UTC-day aggregation of paired L2 deltas on a contiguous UTC calendar grid.
  - Paired 14d and 28d moving-block bootstrap (2,000 resamples, seed=20261218) using the
    identical resampled day-index matrix across all selectable contrasts within a stage.
  - Simultaneous max-|t| bootstrap bounds (95% simultaneous CI and adjusted p-value).
  - Full period, per-asset, sync-overlap, ex-best year/week, 2026 stub, and matched
    right-tail top-decile retention attribution.
  - Immutable trial counter preservation (M_global=34, M_2.0=1, R2.1 seq 2-313, M_v21_prior=4)
    with +1 charged once per distinct new decision family at first formal DEV economic test.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .._common import ResearchError
from .s2_v15_exec_contracts import MS_DAY
from .s2_v15_short72_contracts import ASSETS

MBB_RESAMPLES: int = 2_000
MBB_SEED: int = 20261218
MBB_BLOCK_LENGTHS: tuple[int, ...] = (14, 28)

ALL_PERIODS: tuple[str, ...] = ("2023", "2024", "2025", "2026_stub")
FORWARD_PERIODS: tuple[str, ...] = ("2024", "2025", "2026_stub")

# Expanding calendar-year folds (2023 is warm-up; 2024/2025/2026_stub are forward test folds)
FOLD_2023_START_MS: int = int(datetime(2023, 1, 1, tzinfo=UTC).timestamp()) * 1000
FOLD_2024_START_MS: int = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()) * 1000
FOLD_2025_START_MS: int = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * 1000
FOLD_2026_START_MS: int = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000
CAL_END_EXCL_MS: int = int(datetime(2026, 4, 28, tzinfo=UTC).timestamp()) * 1000

FORWARD_CALENDAR_FOLDS: tuple[tuple[str, int, int], ...] = (
    ("2024", FOLD_2024_START_MS, FOLD_2025_START_MS),
    ("2025", FOLD_2025_START_MS, FOLD_2026_START_MS),
    ("2026_stub", FOLD_2026_START_MS, CAL_END_EXCL_MS),
)

IMMUTABLE_COUNTERS: dict[str, Any] = {
    "M_global": 34,
    "M_2.0": 1,
    "r21_wp4_seq": "2-313",
    "K": 0,
    "M_v21_prior": 4,
    "M_v21_prior_breakdown": {
        "B_W1_V21_B1_FIRST_PULLBACK": 1,
        "B_W1_V21_B2_FAILED_BOUNCE": 1,
        "A_W2_V21_ML2_LOGISTIC": 1,
        "A_W2_V21_ML2_TREE": 1,
    },
}


def period_of_ms(ts_ms: int) -> str:
    yr = datetime.fromtimestamp(ts_ms / 1000.0, UTC).year
    return "2026_stub" if yr == 2026 else str(yr)


def sanitize_json(obj: Any) -> Any:
    """Recursively convert NaN/Inf floats and numpy scalars to strict JSON-safe primitives."""
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(obj, dict):
        return {str(k): sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_json(v) for v in obj]
    return obj


def write_json_strict(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(sanitize_json(payload), fh, allow_nan=False, indent=2, sort_keys=False)
        fh.write("\n")


def build_utc_day_grid(start_ms: int, end_excl_ms: int) -> np.ndarray:
    """Build contiguous UTC midnight timestamps [start_day, end_day_excl)."""
    s0 = start_ms - (start_ms % MS_DAY)
    e0 = (
        end_excl_ms
        if end_excl_ms % MS_DAY == 0
        else (end_excl_ms - (end_excl_ms % MS_DAY) + MS_DAY)
    )
    if e0 <= s0:
        raise ResearchError(f"Invalid UTC day grid bounds [{start_ms}, {end_excl_ms})")
    return np.arange(s0, e0, MS_DAY, dtype=np.int64)


def aggregate_by_origin_day(
    origin_ms: np.ndarray,
    values: np.ndarray,
    cal_days: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Sum per-opportunity values by UTC origin day aligned to ``cal_days``.

    Returns ``(daily_sums, daily_counts)``, each of shape ``(len(cal_days),)``.
    """
    t = np.asarray(origin_ms, dtype=np.int64)
    v = np.asarray(values, dtype=np.float64)
    if len(t) != len(v):
        raise ResearchError(f"Mismatched origin_ms ({len(t)}) and values ({len(v)}) lengths")
    n_days = len(cal_days)
    sums = np.zeros(n_days, dtype=np.float64)
    counts = np.zeros(n_days, dtype=np.int64)
    if len(t) == 0:
        return sums, counts
    day_ts = t - (t % MS_DAY)
    idx = (day_ts - int(cal_days[0])) // MS_DAY
    if np.any(idx < 0) or np.any(idx >= n_days):
        raise ResearchError("Origin timestamps outside calendar day grid")
    np.add.at(sums, idx, v)
    np.add.at(counts, idx, 1)
    return sums, counts


def make_mbb_indices(
    n_days: int,
    block_len: int,
    *,
    n_resamples: int = MBB_RESAMPLES,
    seed: int = MBB_SEED,
) -> np.ndarray:
    """Generate deterministic moving-block bootstrap day-index matrix ``(n_resamples, n_days)``."""
    if n_days < 1 or block_len < 1 or n_resamples < 1:
        raise ResearchError(f"Invalid MBB parameters: n_days={n_days}, block_len={block_len}")
    eff_block = min(block_len, n_days)
    n_starts = n_days - eff_block + 1
    n_blocks = (n_days + eff_block - 1) // eff_block
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n_starts, size=(n_resamples, n_blocks), dtype=np.int64)
    offsets = np.arange(eff_block, dtype=np.int64)
    # Broadcast starts (B, K, 1) + offsets (1, 1, L) -> reshape (B, K*L) -> slice to n_days
    idx = (starts[:, :, None] + offsets[None, None, :]).reshape(n_resamples, n_blocks * eff_block)
    return idx[:, :n_days]


def evaluate_simultaneous_mbb(
    deltas_by_contrast: dict[str, np.ndarray],
    origin_ms: np.ndarray,
    *,
    cal_start_ms: int,
    cal_end_excl_ms: int,
    block_lengths: tuple[int, ...] = MBB_BLOCK_LENGTHS,
    n_resamples: int = MBB_RESAMPLES,
    seed: int = MBB_SEED,
    selectable_names: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Paired 14d/28d moving-block bootstrap + simultaneous max-|t| bounds across contrasts.

    All contrasts share the identical resampled UTC day-index matrix for each block length.
    ``selectable_names`` defines the family over which the simultaneous max-|t| critical value
    is computed (defaults to all keys in ``deltas_by_contrast``).
    """
    t = np.asarray(origin_ms, dtype=np.int64)
    n_opp = len(t)
    cal_days = build_utc_day_grid(cal_start_ms, cal_end_excl_ms)
    n_days = len(cal_days)
    names = list(deltas_by_contrast.keys())
    sel_names = list(selectable_names) if selectable_names is not None else list(names)

    daily_map: dict[str, np.ndarray] = {}
    counts: np.ndarray | None = None
    for name in names:
        d_arr = np.asarray(deltas_by_contrast[name], dtype=np.float64)
        if len(d_arr) != n_opp:
            raise ResearchError(f"Contrast {name} length {len(d_arr)} != {n_opp}")
        daily_sums, c = aggregate_by_origin_day(t, d_arr, cal_days)
        daily_map[name] = daily_sums
        if counts is None:
            counts = c
    if counts is None:
        counts = np.zeros(n_days, dtype=np.int64)
    n_active_days = int(np.sum(counts > 0))

    by_block: dict[str, Any] = {}
    for blk in block_lengths:
        idx_mat = make_mbb_indices(n_days, blk, n_resamples=n_resamples, seed=seed)
        # Active non-overlapping blocks containing >= 1 origin
        non_overlap_blocks = (n_days + blk - 1) // blk
        active_non_overlap = 0
        for b_i in range(non_overlap_blocks):
            if np.any(counts[b_i * blk : (b_i + 1) * blk] > 0):
                active_non_overlap += 1

        obs_mean_opp: dict[str, float] = {}
        obs_sum: dict[str, float] = {}
        se_opp: dict[str, float] = {}
        t_obs: dict[str, float | None] = {}
        pw_ci95: dict[str, tuple[float, float]] = {}
        abs_z_selectable: list[np.ndarray] = []

        for name in names:
            daily = daily_map[name]
            total = float(daily.sum())
            mu_opp = total / n_opp if n_opp > 0 else 0.0
            boot_means = daily[idx_mat].sum(axis=1) / n_opp if n_opp > 0 else np.zeros(n_resamples)
            se = float(np.std(boot_means, ddof=1)) if n_resamples > 1 else 0.0
            ci_lo = float(np.quantile(boot_means, 0.025))
            ci_hi = float(np.quantile(boot_means, 0.975))

            obs_sum[name] = total
            obs_mean_opp[name] = mu_opp
            se_opp[name] = se
            pw_ci95[name] = (ci_lo, ci_hi)
            if se > 1e-15:
                t_val: float | None = float(mu_opp / se)
                z_boot = np.abs(boot_means - mu_opp) / se
            else:
                t_val = 0.0 if abs(mu_opp) <= 1e-15 else None
                z_boot = np.zeros(n_resamples, dtype=np.float64)
            t_obs[name] = t_val
            if name in sel_names:
                abs_z_selectable.append(z_boot)

        if abs_z_selectable:
            max_abs_t = np.max(np.vstack(abs_z_selectable), axis=0)
            q95_max_t = float(np.quantile(max_abs_t, 0.95))
        else:
            max_abs_t = np.zeros(n_resamples, dtype=np.float64)
            q95_max_t = 0.0

        contrasts_out: dict[str, Any] = {}
        for name in names:
            mu = obs_mean_opp[name]
            se = se_opp[name]
            tv = t_obs[name]
            sim_lo = float(mu - q95_max_t * se) if se > 1e-15 else mu
            sim_hi = float(mu + q95_max_t * se) if se > 1e-15 else mu
            p_sim = (
                float(np.mean(max_abs_t >= abs(tv)))
                if tv is not None
                else (1.0 if abs(mu) <= 1e-15 else 0.0)
            )
            contrasts_out[name] = {
                "selectable": name in sel_names,
                "sum_delta": obs_sum[name],
                "mean_delta_per_opp": mu,
                "se_per_opp": se,
                "t_stat": tv,
                "ci95_lo": pw_ci95[name][0],
                "ci95_hi": pw_ci95[name][1],
                "sim_ci95_lo": sim_lo,
                "sim_ci95_hi": sim_hi,
                "p_sim": p_sim,
                "robust_positive_sim": bool(sim_lo > 0.0 and se > 1e-15),
            }

        by_block[f"{blk}d"] = {
            "block_days": int(blk),
            "n_resamples": int(n_resamples),
            "seed": int(seed),
            "n_opportunities": int(n_opp),
            "n_calendar_days": int(n_days),
            "n_active_origin_days": int(n_active_days),
            "effective_blocks_calendar": float(n_days / blk),
            "active_non_overlap_blocks": int(active_non_overlap),
            "selectable_family": sel_names,
            "q95_max_abs_t": q95_max_t,
            "contrasts": contrasts_out,
        }

    return by_block


def top_decile_tail_retention(
    r_parent: np.ndarray,
    r_arm: np.ndarray,
) -> dict[str, Any]:
    """Compute right-tail top-decile retention on matched origins including zeros.

    Identifies the top 10% highest positive net-R origins under the parent policy and
    measures the fraction of that parent positive net-R preserved by the child arm.
    Also reports top 10% across all nonzero parent origins for full transparency.
    """
    rp = np.asarray(r_parent, dtype=np.float64)
    ra = np.asarray(r_arm, dtype=np.float64)
    if len(rp) != len(ra):
        raise ResearchError("Mismatched lengths in top_decile_tail_retention")

    # Primary contract definition: parent top-decile positive net R on matched origins
    pos_idx = np.flatnonzero(rp > 0.0)
    if len(pos_idx) > 0:
        n_top_pos = max(1, math.ceil(0.10 * len(rp)))
        # Use top 10% of all matched origins restricted to positive parent net R
        # (equivalently top decile of parent origins when >10% are winners, else all positive)
        order = np.argsort(rp)[::-1]
        top_all_idx = order[:n_top_pos]
        top_pos_idx = top_all_idx[rp[top_all_idx] > 0.0]
        parent_top_sum = float(rp[top_pos_idx].sum())
        arm_top_sum = float(ra[top_pos_idx].sum())
        retention = float(arm_top_sum / parent_top_sum) if parent_top_sum > 0.0 else None
        flipped_nonpos = float(np.mean(ra[top_pos_idx] <= 0.0)) if len(top_pos_idx) else None
        # Also top 10% strictly among parent positive winners
        n_top_winners = max(1, math.ceil(0.10 * len(pos_idx)))
        top_win_idx = pos_idx[np.argsort(rp[pos_idx])[::-1][:n_top_winners]]
        win_parent_sum = float(rp[top_win_idx].sum())
        win_arm_sum = float(ra[top_win_idx].sum())
        win_ret = float(win_arm_sum / win_parent_sum) if win_parent_sum > 0.0 else None
    else:
        top_pos_idx = np.empty(0, dtype=np.int64)
        parent_top_sum = 0.0
        arm_top_sum = 0.0
        retention = None
        flipped_nonpos = None
        win_ret = None

    return {
        "n_matched_origins": len(rp),
        "n_parent_positive": len(pos_idx),
        "n_top_decile_matched": len(top_pos_idx),
        "parent_top_decile_sum_r": parent_top_sum,
        "arm_top_decile_sum_r": arm_top_sum,
        "retention_ratio": retention,
        "passes_85pct": bool(retention is not None and retention >= 0.85 - 1e-12),
        "flipped_nonpositive_rate": flipped_nonpos,
        "top_decile_of_winners_only_retention": win_ret,
    }


def paired_slice_breakdowns(
    df: pd.DataFrame,
    col_arm: str,
    col_ctrl: str,
    *,
    periods: tuple[str, ...] = ALL_PERIODS,
) -> dict[str, Any]:
    """Compute paired breakdowns by period, asset, sync overlap, ex-best year/week, 2026 stub, and tail."""
    r_arm = df[col_arm].to_numpy(dtype=np.float64)
    r_ctrl = df[col_ctrl].to_numpy(dtype=np.float64)
    delta = r_arm - r_ctrl

    def _agg(mask: np.ndarray) -> dict[str, Any]:
        n = int(np.sum(mask))
        if n == 0:
            return {
                "n": 0,
                "arm_sum_r": 0.0,
                "ctrl_sum_r": 0.0,
                "delta_sum_r": 0.0,
                "arm_mean_r": None,
                "ctrl_mean_r": None,
                "delta_mean_r": None,
            }
        a_s = float(r_arm[mask].sum())
        c_s = float(r_ctrl[mask].sum())
        d_s = float(delta[mask].sum())
        return {
            "n": n,
            "arm_sum_r": a_s,
            "ctrl_sum_r": c_s,
            "delta_sum_r": d_s,
            "arm_mean_r": a_s / n,
            "ctrl_mean_r": c_s / n,
            "delta_mean_r": d_s / n,
        }

    per_series = df["period"].to_numpy()
    by_period = {p: _agg(per_series == p) for p in periods}
    active_periods = [p for p in periods if by_period[p]["n"] > 0]
    periods_improved = sum(
        1 for p in active_periods if (by_period[p]["delta_sum_r"] or 0.0) > 1e-15
    )

    sym_series = df["symbol"].to_numpy()
    by_asset = {a: _agg(sym_series == a) for a in ASSETS}

    sync_series = df["same_side_batch"].to_numpy(dtype=np.int64)
    by_sync = {
        "1": _agg(sync_series == 1),
        "2": _agg(sync_series == 2),
        "3": _agg(sync_series == 3),
        ">=2": _agg(sync_series >= 2),
    }

    # Ex-best year (drop single calendar period with highest delta_sum_r)
    if active_periods:
        best_year = max(active_periods, key=lambda p: by_period[p]["delta_sum_r"])
        ex_best_year = {
            "dropped_period": best_year,
            "dropped_delta_sum_r": by_period[best_year]["delta_sum_r"],
            **_agg(per_series != best_year),
        }
    else:
        ex_best_year = {
            "dropped_period": None,
            "dropped_delta_sum_r": 0.0,
            **_agg(np.zeros(len(df), bool)),
        }

    # Ex-best UTC 7-day week
    oms = df["origin_ms"].to_numpy(dtype=np.int64)
    if len(oms) > 0:
        week_ids = oms // (7 * MS_DAY)
        uniq_w, inv_w = np.unique(week_ids, return_inverse=True)
        w_sums = np.bincount(inv_w, weights=delta)
        best_w_pos = int(np.argmax(w_sums))
        best_w_id = int(uniq_w[best_w_pos])
        ex_best_week = {
            "dropped_week_start_ms": best_w_id * 7 * MS_DAY,
            "dropped_delta_sum_r": float(w_sums[best_w_pos]),
            **_agg(week_ids != best_w_id),
        }
    else:
        ex_best_week = {
            "dropped_week_start_ms": None,
            "dropped_delta_sum_r": 0.0,
            **_agg(np.zeros(0, bool)),
        }

    return {
        "overall": _agg(np.ones(len(df), dtype=bool)),
        "by_period": by_period,
        "active_periods_count": len(active_periods),
        "periods_improved": periods_improved,
        "by_asset": by_asset,
        "by_sync": by_sync,
        "ex_best_year": ex_best_year,
        "ex_best_week": ex_best_week,
        "stub_2026": by_period.get("2026_stub", _agg(np.zeros(len(df), dtype=bool))),
        "top_decile_retention": top_decile_tail_retention(r_ctrl, r_arm),
    }


@dataclass
class TrialLedger:
    """Immutable exploration_log.jsonl trial accounting for PKG-R22-B-ALPHA."""

    package_id: str = "PKG-R22-B-ALPHA-20261218"
    records: list[dict[str, Any]] = field(default_factory=list)
    charged_families: dict[str, int] = field(default_factory=dict)

    @property
    def m_v21_package_delta(self) -> int:
        return int(sum(self.charged_families.values()))

    @property
    def m_v21_cumulative(self) -> int:
        return int(IMMUTABLE_COUNTERS["M_v21_prior"]) + self.m_v21_package_delta

    def log(
        self,
        *,
        event: str,
        stage: str,
        family_id: str | None,
        variant_id: str,
        charge_if_new_family: bool = False,
        verdict: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one exploration event, charging +1 at most once per distinct decision family."""
        increment = 0
        if charge_if_new_family:
            if not family_id:
                raise ResearchError("charge_if_new_family=True requires a non-empty family_id")
            if family_id not in self.charged_families:
                self.charged_families[family_id] = 1
                increment = 1

        rec: dict[str, Any] = {
            "seq_pkg": len(self.records) + 1,
            "package": self.package_id,
            "stage": stage,
            "event": event,
            "family_id": family_id,
            "variant_id": variant_id,
            "m_v21_increment": increment,
            "m_v21_pkg_total": self.m_v21_package_delta,
            "m_v21_cumulative": self.m_v21_cumulative,
            "immutable_counters": {
                "M_global": IMMUTABLE_COUNTERS["M_global"],
                "M_2.0": IMMUTABLE_COUNTERS["M_2.0"],
                "r21_wp4_seq": IMMUTABLE_COUNTERS["r21_wp4_seq"],
                "K": IMMUTABLE_COUNTERS["K"],
                "M_v21_prior": IMMUTABLE_COUNTERS["M_v21_prior"],
            },
            "verdict": verdict,
            "details": sanitize_json(details or {}),
        }
        self.records.append(rec)
        return rec

    def summary(self) -> dict[str, Any]:
        return {
            "immutable_counters": dict(IMMUTABLE_COUNTERS),
            "charged_families": dict(self.charged_families),
            "m_v21_package_delta": self.m_v21_package_delta,
            "m_v21_cumulative": self.m_v21_cumulative,
            "total_log_entries": len(self.records),
        }

    def write_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for rec in self.records:
                fh.write(json.dumps(sanitize_json(rec), allow_nan=False, separators=(",", ":")))
                fh.write("\n")
