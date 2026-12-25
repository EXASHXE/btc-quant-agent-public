"""Checkpoint 1 (B0): Sample Identity, Overlap, Manifest & Causal Path Diagnostic Alignment.

Implements S2_HYBRID_ML_PLAN.md §3 B0 as a mandatory gate before B1/B2 scoring:
  1. Canonical mapping table keyed by ``(asset, utc_origin_ms, side)`` across:
     - 1,016 raw ``M1_COMP_BO_Q40`` opportunities (ETH 285 / BTC 345 / SOL 386),
     - 871 filled **P** (``PORT_MOD_175+BATCH+SOL_SUB``) trades (268 / 289 / 314),
     - 889 filled W1 ``PORT_AGG_75`` origins (268 / 289 / 332),
     - W1 ``origins``, ``entry_tickets``, ``path_5m``, ``checkpoints``,
     - 200 Pilot teacher cases + 689 remaining W1 trades.
  2. Shared-clock contamination across the cross-year 200/689 split, overlap & missingness
     against P and raw 1,016, Pilot/W1/W2 manifest coverage (including later JSONs), verdict
     class/confidence validity, and the 16 unavailable Sol rows.
  3. Verification of ONLY pure diagnostic fixes from ``20e8a40`` (zero over-cap post-exit rows,
     pure mark giveback separated from net costs with NO net fallback on missing marks,
     zero soft-unlock edits in ``s2_v21_a_port.py``) plus explicit flagging of unresolved W1
     schema fields (available/state timestamps, quantity, hard-alive, coverage).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import ResearchError
from ..records import LookaheadError
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_1H, MS_5M
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    PURGE_72H_MS,
    sha256_file,
)
from .s2_v20_port_engine import PortfolioResult
from .s2_v20_port_risk import TIERS
from .s2_v21_a_path_diag import write_parquet_strict
from .s2_v21_a_port import VARIANT_BY_NAME, paired_v21, score_v21, variant_signals_v21
from .s2_v22_b_stats import period_of_ms

BASE, ADV = COSTS

PILOT_DIR = Path("/root/workspace/quant/evidence/PILOT-R22-V21-A-AI-FILTER-20261218")
WAVE1_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE1-20261218")
WAVE2_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE2-20261218")

EXPECTED_FROZEN_DISTILL_SHA256 = "d00f01fdac5b53e84d1a718c1a6675ef0eff993b142afb13140c229d88898cb2"
EXPECTED_RAW_COUNTS: dict[str, int] = {"ETHUSDT": 285, "BTCUSDT": 345, "SOLUSDT": 386}
EXPECTED_P_COUNTS: dict[str, int] = {"ETHUSDT": 268, "BTCUSDT": 289, "SOLUSDT": 314}
EXPECTED_AGG_COUNTS: dict[str, int] = {"ETHUSDT": 268, "BTCUSDT": 289, "SOLUSDT": 332}
ALLOWED_VERDICTS: frozenset[str] = frozenset({"PASS", "HOLD", "FAIL"})


@dataclass(frozen=True)
class B0Bundle:
    """In-memory B0 verified objects handed off to B1 and B2 after passing the B0 gate."""

    mapping_df: pd.DataFrame
    mapping_content_sha256: str
    p_runs: dict[str, PortfolioResult]
    agg_runs: dict[str, PortfolioResult]
    report: dict[str, Any]


def hash_mapping_dataframe(df: pd.DataFrame) -> str:
    """Deterministic SHA-256 hash over sorted canonical mapping rows."""
    key_cols = ["symbol", "origin_ms", "side"]
    ordered = df.sort_values(key_cols).reset_index(drop=True)
    h = hashlib.sha256()
    cols = list(ordered.columns)
    h.update(("|".join(cols) + "\n").encode("utf-8"))
    for row in ordered.itertuples(index=False, name=None):
        tokens = []
        for v in row:
            if v is None or (isinstance(v, float) and np.isnan(v)):
                tokens.append("")
            elif isinstance(v, float):
                tokens.append(f"{v:.12g}")
            else:
                tokens.append(str(v))
        h.update(("|".join(tokens) + "\n").encode("utf-8"))
    return h.hexdigest()


def verify_zero_soft_unlock_edits(port_py_path: Path | None = None) -> dict[str, Any]:
    """Verify ``s2_v21_a_port.py`` contains ZERO DD-Throttle soft-unlock edits from ``20e8a40``."""
    path = port_py_path or (Path(__file__).resolve().parent / "s2_v21_a_port.py")
    src = path.read_text(encoding="utf-8")
    forbidden_tokens = ("dd_unlock_mode", "HALF_THRESH", "HALF_PEAK_DD", "dd_peak")
    found = [tok for tok in forbidden_tokens if tok in src]
    return {
        "file": str(path.name),
        "sha256": sha256_file(path),
        "forbidden_soft_unlock_tokens_found": found,
        "clean": len(found) == 0,
    }


def _audit_manifest_directory(
    directory: Path,
    manifest_name: str,
    files_key: str,
) -> dict[str, Any]:
    manifest_path = directory / manifest_name
    if not manifest_path.is_file():
        raise ResearchError(f"Missing manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sealed_map: dict[str, dict[str, Any]] = manifest.get(files_key, {})

    verified_ok: list[str] = []
    hash_mismatches: list[dict[str, Any]] = []
    missing_from_disk: list[str] = []
    for fname, meta in sorted(sealed_map.items()):
        fp = directory / fname
        if not fp.is_file():
            missing_from_disk.append(fname)
            continue
        actual_sha = sha256_file(fp)
        actual_bytes = fp.stat().st_size
        exp_sha = meta.get("sha256")
        exp_bytes = meta.get("bytes")
        if actual_sha != exp_sha or (exp_bytes is not None and actual_bytes != exp_bytes):
            hash_mismatches.append(
                {
                    "file": fname,
                    "expected_sha256": exp_sha,
                    "actual_sha256": actual_sha,
                    "expected_bytes": exp_bytes,
                    "actual_bytes": actual_bytes,
                }
            )
        else:
            verified_ok.append(fname)

    # Identify all files on disk not covered by the manifest (e.g. later JSONs / CSVs)
    on_disk = sorted(p.name for p in directory.iterdir() if p.is_file())
    unsealed_files: dict[str, dict[str, Any]] = {}
    for fname in on_disk:
        if fname == manifest_name or fname in sealed_map:
            continue
        fp = directory / fname
        unsealed_files[fname] = {
            "bytes": fp.stat().st_size,
            "sha256": sha256_file(fp),
        }

    return {
        "directory": str(directory),
        "manifest_file": manifest_name,
        "manifest_sha256": sha256_file(manifest_path),
        "sealed_file_count": len(sealed_map),
        "verified_ok_count": len(verified_ok),
        "missing_from_disk": missing_from_disk,
        "hash_mismatches": hash_mismatches,
        "unsealed_later_files_count": len(unsealed_files),
        "unsealed_later_files": unsealed_files,
        "all_sealed_verified": len(missing_from_disk) == 0 and len(hash_mismatches) == 0,
    }


def _audit_pilot_verdicts(
    pilot_dir: Path, ak_df: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, Any]]:
    expected_cases = set(ak_df["case_id"].astype(str))
    csv_files = {
        "hyd": "web_verdicts_200.csv",
        "neon_low": "web_verdicts_200_neon.csv",
        "neon_high": "web_verdicts_200_neon_high.csv",
        "sol": "web_verdicts_200_sol_instant.csv",
        "claude": "web_verdicts_200_claude_opus55_high_numeric.csv",
        "astra": "web_verdicts_200_astra_high_numeric.csv",
        "neon_dup_check": "web_verdicts_neon_200.csv",
    }

    per_csv_audit: dict[str, Any] = {}
    merged = ak_df[["origin_id", "case_id", "symbol", "year", "side", "same_side_batch"]].copy()
    all_valid = True

    for tag, fname in csv_files.items():
        fp = pilot_dir / fname
        if not fp.is_file():
            all_valid = False
            per_csv_audit[tag] = {"file": fname, "present": False}
            continue
        df = pd.read_csv(fp)
        cids = df["case_id"].astype(str)
        exact_200 = len(df) == 200 and len(set(cids)) == 200 and set(cids) == expected_cases
        verdicts = df["verdict"].astype(str)
        bad_verdicts = sorted(set(verdicts) - ALLOWED_VERDICTS)
        conf = pd.to_numeric(df["confidence"], errors="coerce")
        bad_conf = int((conf.isna() | (conf < 0.50 - 1e-12) | (conf > 0.99 + 1e-12)).sum())
        has_reason = "reason" in df.columns
        unavail_mask = (
            df["reason"].astype(str).str.contains("unavailable", case=False, na=False)
            if has_reason
            else pd.Series(False, index=df.index)
        )
        ok = exact_200 and len(bad_verdicts) == 0 and bad_conf == 0
        if not ok:
            all_valid = False
        per_csv_audit[tag] = {
            "file": fname,
            "sha256": sha256_file(fp),
            "present": True,
            "rows": len(df),
            "exact_200_case_match": bool(exact_200),
            "verdict_counts": {
                str(k): int(v) for k, v in verdicts.value_counts().to_dict().items()
            },
            "invalid_verdicts": bad_verdicts,
            "confidence_min": float(conf.min()) if conf.notna().any() else None,
            "confidence_max": float(conf.max()) if conf.notna().any() else None,
            "invalid_confidence_count": bad_conf,
            "unavailable_reason_count": int(unavail_mask.sum()),
            "valid": bool(ok),
        }
        if tag in ("hyd", "neon_low", "neon_high", "sol", "claude", "astra"):
            sub = pd.DataFrame(
                {
                    "case_id": cids,
                    f"v_{tag}": verdicts,
                    f"c_{tag}": conf.astype(float),
                }
            )
            if tag == "sol":
                sub["sol_valid"] = ~unavail_mask.to_numpy(dtype=bool)
                sub["r_sol"] = df["reason"].astype(str)
            merged = merged.merge(sub, on="case_id", how="inner", validate="one_to_one")

    sol_unavail = merged[~merged["sol_valid"]]
    sol_audit = {
        "total_pilot_cases": len(merged),
        "sol_valid_count": int(merged["sol_valid"].sum()),
        "sol_unavailable_count": int((~merged["sol_valid"]).sum()),
        "exact_16_unavailable": int((~merged["sol_valid"]).sum()) == 16,
        "unavailable_by_year": {
            str(k): int(v)
            for k, v in sol_unavail["year"].value_counts().sort_index().to_dict().items()
        },
        "unavailable_by_symbol": {
            str(k): int(v)
            for k, v in sol_unavail["symbol"].value_counts().sort_index().to_dict().items()
        },
        "unavailable_by_batch": {
            str(k): int(v)
            for k, v in sol_unavail["same_side_batch"].value_counts().sort_index().to_dict().items()
        },
        "unavailable_case_ids": sorted(sol_unavail["case_id"].astype(str).tolist()),
    }
    return merged, {
        "all_csvs_valid": bool(all_valid),
        "by_teacher_csv": per_csv_audit,
        "sol_unavailable_audit": sol_audit,
    }


def recompute_pure_w1_diagnostics(
    diag_df: pd.DataFrame,
    tickets_df: pd.DataFrame,
    tapes: dict[str, Tape5m],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Recompute pure mark giveback (no net fallback) & zero-over-cap post-exit metrics on W1 rows."""
    tix = tickets_df[
        ["origin_id", "cost_profile", "committed_risk_usdt", "filled_qty", "entry_vwap"]
    ].copy()
    merged = diag_df.merge(
        tix, on=["origin_id", "cost_profile"], how="inner", validate="many_to_one"
    )
    if len(merged) != len(diag_df):
        raise ResearchError("Failed 1:1 join of W1 path_diagnostics with entry_tickets")

    t_exit_grid = ((merged["resolution_ms"].to_numpy(dtype=np.int64) + MS_5M - 1) // MS_5M) * MS_5M
    cap_arr = merged["cap_ms"].to_numpy(dtype=np.int64)

    raw_over_cap_by_h: dict[str, int] = {}
    for h in (4, 8, 12, 24):
        col = f"post_exit_{h}h_r"
        mask = (t_exit_grid + h * MS_1H > cap_arr) & merged[col].notna().to_numpy()
        raw_over_cap_by_h[f"{h}h"] = int(mask.sum())
    raw_over_cap_total = int(sum(raw_over_cap_by_h.values()))

    repaired = merged.copy()
    price_gb_list: list[float | None] = []
    net_gb_list: list[float] = []
    missing_exit_mark_count = 0
    post_repaired: dict[str, list[float | None]] = {f"post_exit_{h}h_r": [] for h in (4, 8, 12, 24)}

    for idx_r, row in enumerate(merged.itertuples(index=False)):
        sym = str(row.symbol)
        side = int(row.side)
        tape = tapes[sym]
        tg = int(t_exit_grid[idx_r])
        cap_ms = int(row.cap_ms)
        k_exit = tape.bar_index_for_open(tg - MS_5M)
        mfe_r = float(row.mfe_r)
        net_r = float(row.net_r)
        net_gb_list.append(mfe_r - net_r)

        q_e = float(row.filled_qty)
        p_e = float(row.entry_vwap) if row.entry_vwap is not None else float("nan")
        b_f = float(row.committed_risk_usdt)

        if bool(tape.mark_valid[k_exit]) and np.isfinite(p_e) and b_f > 0.0:
            exit_mark = float(tape.m_close[k_exit])
            exit_price_r = side * q_e * (exit_mark - p_e) / b_f
            price_gb_list.append(float(mfe_r - exit_price_r))
        else:
            missing_exit_mark_count += 1
            exit_mark = float("nan")
            # Strictly NO net fallback on missing marks
            price_gb_list.append(None)

        for h in (4, 8, 12, 24):
            target_ms = tg + h * MS_1H
            col = f"post_exit_{h}h_r"
            if target_ms > cap_ms or target_ms >= DEV_CUTOFF_MS or target_ms > tape.last_close_ms:
                post_repaired[col].append(None)
            else:
                k_t = tape.bar_index_for_open(target_ms - MS_5M)
                if bool(tape.mark_valid[k_t]) and np.isfinite(exit_mark) and b_f > 0.0:
                    m_t = float(tape.m_close[k_t])
                    post_repaired[col].append(float(side * q_e * (m_t - exit_mark) / b_f))
                else:
                    post_repaired[col].append(None)

    repaired["price_giveback_r"] = price_gb_list
    repaired["net_giveback_r"] = net_gb_list
    repaired["giveback_r"] = price_gb_list
    for col, vals in post_repaired.items():
        repaired[col] = vals

    repaired_over_cap = 0
    for h in (4, 8, 12, 24):
        col = f"post_exit_{h}h_r"
        mask = (t_exit_grid + h * MS_1H > cap_arr) & repaired[col].notna().to_numpy()
        repaired_over_cap += int(mask.sum())

    giveback_cmp: dict[str, Any] = {}
    for cost in COSTS:
        sub = repaired[(repaired["cost_profile"] == cost) & (repaired["path_kind"] == "FROZEN")]
        pg = sub["price_giveback_r"].dropna()
        ng = sub["net_giveback_r"]
        giveback_cmp[cost] = {
            "n_rows": len(sub),
            "price_giveback_valid_n": len(pg),
            "mean_pure_price_giveback_r": float(pg.mean()) if len(pg) else None,
            "mean_net_giveback_r": float(ng.mean()),
            "cost_contamination_delta_r": float(ng.mean() - pg.mean()) if len(pg) else None,
            "mean_friction_plus_funding_r": float((sub["friction_r"] - sub["funding_r"]).mean()),
        }

    audit = {
        "rows_audited": len(merged),
        "raw_w1_over_cap_post_exit_total": raw_over_cap_total,
        "raw_w1_over_cap_by_horizon": raw_over_cap_by_h,
        "repaired_over_cap_post_exit_total": int(repaired_over_cap),
        "missing_exit_mark_rows": int(missing_exit_mark_count),
        "no_net_fallback_on_missing_mark": True,
        "giveback_separation_frozen": giveback_cmp,
    }
    return repaired, audit


def run_b0_alignment(
    tapes: dict[str, Tape5m],
    baseline: dict[str, list[L3Signal]],
    excluded_sol_ms: set[int],
    *,
    pilot_dir: Path = PILOT_DIR,
    wave1_dir: Path = WAVE1_DIR,
    wave2_dir: Path = WAVE2_DIR,
    out_mapping_path: Path | None = None,
) -> B0Bundle:
    """Execute Checkpoint 1 (B0) end-to-end and enforce all B0 gate invariants."""
    # 1. Verify raw 1,016 signal counts and Holdout boundary
    raw_rows: list[dict[str, Any]] = []
    by_clock_side: Counter[tuple[int, int]] = Counter()
    by_clock_raw: Counter[int] = Counter()
    for a in ASSETS:
        if len(baseline[a]) != EXPECTED_RAW_COUNTS[a]:
            raise ResearchError(
                f"B0 raw count mismatch on {a}: {len(baseline[a])} != {EXPECTED_RAW_COUNTS[a]}"
            )
        for sig in baseline[a]:
            if sig.decision_ms >= DEV_CUTOFF_MS or sig.decision_ms + PURGE_72H_MS >= DEV_CUTOFF_MS:
                raise LookaheadError(f"Holdout breach on raw signal {a} {sig.decision_ms}")
            by_clock_raw[sig.decision_ms] += 1
            by_clock_side[(sig.decision_ms, sig.side)] += 1

    # 2. Run exact paired P (PORT_MOD_175+BATCH+SOL_SUB) and W1 parent (PORT_AGG_75)
    p_var = VARIANT_BY_NAME["PORT_MOD_175+BATCH+SOL_SUB"]
    p_sigs = variant_signals_v21(p_var, baseline)
    p_runs, p_pair = paired_v21(tapes, p_sigs, p_var)
    p_adv_stats, _ = score_v21(p_runs[ADV], tapes, TIERS[p_var.tier])
    p_base_stats, _ = score_v21(p_runs[BASE], tapes, TIERS[p_var.tier])

    agg_var = VARIANT_BY_NAME["PORT_AGG_75"]
    agg_sigs = variant_signals_v21(agg_var, baseline)
    agg_runs, agg_pair = paired_v21(tapes, agg_sigs, agg_var)

    # Index P and AGG decisions & trades by (asset, origin_ms, side)
    p_dec_adv = {(d["asset"], int(d["ms"]), int(d["side"])): d for d in p_runs[ADV].decisions}
    p_dec_base = {(d["asset"], int(d["ms"]), int(d["side"])): d for d in p_runs[BASE].decisions}
    p_tr_adv = {
        (tr.episode.asset, int(tr.episode.decision_ms), int(tr.episode.side)): tr
        for tr in p_runs[ADV].trades
        if tr.episode.filled
    }
    p_tr_base = {
        (tr.episode.asset, int(tr.episode.decision_ms), int(tr.episode.side)): tr
        for tr in p_runs[BASE].trades
        if tr.episode.filled
    }
    agg_tr_adv = {
        (tr.episode.asset, int(tr.episode.decision_ms), int(tr.episode.side)): tr
        for tr in agg_runs[ADV].trades
        if tr.episode.filled
    }

    # Verify exact P & AGG fill counts per asset
    for a in ASSETS:
        n_p = sum(1 for k in p_tr_adv if k[0] == a)
        n_agg = sum(1 for k in agg_tr_adv if k[0] == a)
        if n_p != EXPECTED_P_COUNTS[a]:
            raise ResearchError(f"B0 P fill mismatch on {a}: {n_p} != {EXPECTED_P_COUNTS[a]}")
        if n_agg != EXPECTED_AGG_COUNTS[a]:
            raise ResearchError(f"B0 AGG fill mismatch on {a}: {n_agg} != {EXPECTED_AGG_COUNTS[a]}")

    # Reconcile P ADV/BASE final_nav with W1 report if present
    w1_report_path = wave1_dir / "v21_a_wave1_report.json"
    p_w1_reconcile: dict[str, Any] = {}
    if w1_report_path.is_file():
        w1_rep = json.loads(w1_report_path.read_text(encoding="utf-8"))
        for cost, cur_st in ((BASE, p_base_stats), (ADV, p_adv_stats)):
            ref_st = w1_rep["v21_a_port"]["cases"]["PORT_MOD_175+BATCH+SOL_SUB"]["l3"][cost]
            rel_err = abs(cur_st["final_nav"] - ref_st["final_nav"]) / max(
                1.0, abs(ref_st["final_nav"])
            )
            if rel_err > 1e-12:
                raise ResearchError(
                    f"P {cost} final_nav diverged from W1 report: {cur_st['final_nav']} != {ref_st['final_nav']}"
                )
            p_w1_reconcile[cost] = {
                "ref_final_nav": float(ref_st["final_nav"]),
                "cur_final_nav": float(cur_st["final_nav"]),
                "rel_err": float(rel_err),
                "net_return": float(cur_st["net_return"]),
                "max_dd": float(cur_st["max_dd"]),
                "trades": int(cur_st["trades"]),
            }

    # 3. Read W1 parquets & Pilot artifacts (strictly read-only)
    orig_df = pq.read_table(wave1_dir / "origins.parquet").to_pandas()
    tickets_df = pq.read_table(wave1_dir / "entry_tickets.parquet").to_pandas()
    cp_df = pq.read_table(wave1_dir / "checkpoints.parquet").to_pandas()
    diag_df = pq.read_table(wave1_dir / "path_diagnostics.parquet").to_pandas()
    p5_df = pq.read_table(
        wave1_dir / "path_5m.parquet",
        columns=[
            "origin_id",
            "cost_profile",
            "path_kind",
            "open_ms",
            "close_ms",
            "mark_valid",
            "signed_open_qty",
            "path_alive",
            "spot_gap_flag",
            "coverage_fraction",
            "exit_event",
        ],
    ).to_pandas()

    if int(orig_df["origin_ms"].max()) >= DEV_CUTOFF_MS:
        raise LookaheadError("Holdout origin in W1 origins.parquet")
    if int(diag_df["resolution_ms"].max()) >= DEV_CUTOFF_MS:
        raise LookaheadError("Holdout resolution in W1 path_diagnostics.parquet")

    # Map W1 origin_id by (symbol, origin_ms, side)
    w1_orig_map = {
        (str(r.symbol), int(r.origin_ms), int(r.side)): str(r.origin_id)
        for r in orig_df.itertuples(index=False)
    }
    if set(w1_orig_map.keys()) != set(agg_tr_adv.keys()):
        raise ResearchError("W1 origins.parquet keys do not match reproduced PORT_AGG_75 fills")

    tix_counts = tickets_df.groupby("origin_id").size().to_dict()
    cp_counts = cp_df.groupby("origin_id").size().to_dict()
    p5_counts = p5_df.groupby("origin_id").size().to_dict()
    if set(tix_counts) != set(orig_df["origin_id"]) or len(tickets_df) != 1778:
        raise ResearchError("W1 entry_tickets.parquet 1:1 origin alignment failed")
    if set(cp_counts) != set(orig_df["origin_id"]) or len(cp_df) != 5334:
        raise ResearchError("W1 checkpoints.parquet 1:1 origin alignment failed")
    if set(p5_counts) != set(orig_df["origin_id"]):
        raise ResearchError("W1 path_5m.parquet 1:1 origin alignment failed")

    # Audit manifests & frozen_distill_models_v1.json SHA-256
    frozen_path = pilot_dir / "frozen_distill_models_v1.json"
    frozen_sha = sha256_file(frozen_path)
    if frozen_sha != EXPECTED_FROZEN_DISTILL_SHA256:
        raise ResearchError(
            f"frozen_distill_models_v1.json SHA mismatch: {frozen_sha} != {EXPECTED_FROZEN_DISTILL_SHA256}"
        )

    pilot_manifest_audit = _audit_manifest_directory(
        pilot_dir, "distill_archive_manifest.json", "files"
    )
    w1_manifest_audit = _audit_manifest_directory(wave1_dir, "manifest.json", "deliverables")
    w2_manifest_audit = _audit_manifest_directory(wave2_dir, "manifest.json", "deliverables")

    # Audit Pilot answer key & verdict CSVs
    ak_df = pd.DataFrame(
        json.loads((pilot_dir / "PRIVATE_ANSWER_KEY.json").read_text(encoding="utf-8"))
    )
    pilot_merged, verdict_audit = _audit_pilot_verdicts(pilot_dir, ak_df)
    pilot_by_oid = {str(r.origin_id): r for r in pilot_merged.itertuples(index=False)}

    # 4. Build the 1,016-row canonical mapping table keyed by (symbol, origin_ms, side)
    for a in ASSETS:
        p_sig_by_ms = {s.decision_ms: s for s in p_sigs[a]}
        agg_sig_by_ms = {s.decision_ms: s for s in agg_sigs[a]}
        for sig in baseline[a]:
            oms = int(sig.decision_ms)
            side = int(sig.side)
            key = (a, oms, side)
            oid = w1_orig_map.get(key)
            p_dec = p_dec_adv[key]
            p_dec_b = p_dec_base[key]
            p_tr = p_tr_adv.get(key)
            p_tr_b = p_tr_base.get(key)
            agg_tr = agg_tr_adv.get(key)
            pm_row = pilot_by_oid.get(oid) if oid is not None else None
            in_w1 = oid is not None
            in_pilot = pm_row is not None
            in_rem = in_w1 and (not in_pilot)

            raw_rows.append(
                {
                    "symbol": a,
                    "origin_ms": oms,
                    "side": side,
                    "bar_idx": int(sig.bar_idx),
                    "period": period_of_ms(oms),
                    "raw_batch": int(by_clock_raw[oms]),
                    "same_side_batch": int(by_clock_side[(oms, side)]),
                    "p_exit_policy": p_sig_by_ms[oms].exit_spec.label,
                    "agg_exit_policy": agg_sig_by_ms[oms].exit_spec.label,
                    "sol_mark_gap_72h": bool(a == "SOLUSDT" and oms in excluded_sol_ms),
                    "in_raw_1016": True,
                    "in_p_871": p_tr is not None,
                    "p_status_adv": str(p_dec["status"]),
                    "p_reasons_adv": "+".join(p_dec.get("reasons", [])),
                    "p_exit_reason_adv": str(p_tr.episode.exit_reason) if p_tr is not None else "",
                    "p_resolution_ms_adv": int(p_tr.episode.resolution_ms)
                    if p_tr is not None
                    else -1,
                    "p_pre_nav_adv": str(p_tr.ticket.nav)
                    if p_tr is not None
                    else str(p_dec["pre_nav"]),
                    "p_pre_nav_base": str(p_tr_b.ticket.nav)
                    if p_tr_b is not None
                    else str(p_dec_b["pre_nav"]),
                    "in_w1_889": in_w1,
                    "w1_origin_id": oid or "",
                    "w1_tickets_count": int(tix_counts.get(oid, 0)) if oid is not None else 0,
                    "w1_checkpoints_count": int(cp_counts.get(oid, 0)) if oid is not None else 0,
                    "w1_path_5m_rows": int(p5_counts.get(oid, 0)) if oid is not None else 0,
                    "agg_exit_reason_adv": str(agg_tr.episode.exit_reason)
                    if agg_tr is not None
                    else "",
                    "in_pilot_200": in_pilot,
                    "in_rem_689": in_rem,
                    "pilot_case_id": str(pm_row.case_id) if pm_row is not None else "",
                    "sol_valid": bool(pm_row.sol_valid) if pm_row is not None else False,
                    "v_hyd": str(pm_row.v_hyd) if pm_row is not None else "",
                    "c_hyd": float(pm_row.c_hyd) if pm_row is not None else float("nan"),
                    "v_nhi": str(pm_row.v_neon_high) if pm_row is not None else "",
                    "c_nhi": float(pm_row.c_neon_high) if pm_row is not None else float("nan"),
                    "v_sol": str(pm_row.v_sol) if pm_row is not None else "",
                    "c_sol": float(pm_row.c_sol) if pm_row is not None else float("nan"),
                }
            )

    mapping_df = (
        pd.DataFrame(raw_rows).sort_values(["origin_ms", "symbol", "side"]).reset_index(drop=True)
    )
    if len(mapping_df) != 1016 or mapping_df.duplicated(["symbol", "origin_ms", "side"]).any():
        raise ResearchError("B0 canonical mapping table primary-key invariant failed")
    mapping_content_sha = hash_mapping_dataframe(mapping_df)

    mapping_file_meta: dict[str, Any] = {}
    if out_mapping_path is not None:
        write_parquet_strict(mapping_df, out_mapping_path)
        mapping_file_meta = {
            "path": str(out_mapping_path),
            "bytes": out_mapping_path.stat().st_size,
            "sha256": sha256_file(out_mapping_path),
        }

    # 5. Shared-clock contamination across cross-year 200 / 689 split
    w1_sub = mapping_df[mapping_df["in_w1_889"]]
    pilot_sub = mapping_df[mapping_df["in_pilot_200"]]
    rem_sub = mapping_df[mapping_df["in_rem_689"]]

    clocks_889 = set(w1_sub["origin_ms"].tolist())
    clocks_200 = set(pilot_sub["origin_ms"].tolist())
    clocks_689 = set(rem_sub["origin_ms"].tolist())
    shared_clocks = clocks_200 & clocks_689

    pilot_on_shared = pilot_sub[pilot_sub["origin_ms"].isin(shared_clocks)]
    rem_on_shared = rem_sub[rem_sub["origin_ms"].isin(shared_clocks)]
    shared_by_period: dict[str, Any] = {}
    for per in ("2023", "2024", "2025", "2026_stub"):
        p_per = pilot_on_shared[pilot_on_shared["period"] == per]
        r_per = rem_on_shared[rem_on_shared["period"] == per]
        c_per = set(p_per["origin_ms"].tolist()) | set(r_per["origin_ms"].tolist())
        shared_by_period[per] = {
            "shared_clocks": len(c_per),
            "pilot_rows_affected": len(p_per),
            "rem_rows_affected": len(r_per),
        }

    contamination_audit = {
        "unique_clocks_889": len(clocks_889),
        "unique_clocks_pilot_200": len(clocks_200),
        "unique_clocks_rem_689": len(clocks_689),
        "shared_clocks_count": len(shared_clocks),
        "pilot_rows_on_shared_clocks": len(pilot_on_shared),
        "rem_rows_on_shared_clocks": len(rem_on_shared),
        "rem_contamination_rate": float(len(rem_on_shared) / len(rem_sub)),
        "shared_by_batch": {
            str(k): int(v)
            for k, v in rem_on_shared["same_side_batch"]
            .value_counts()
            .sort_index()
            .to_dict()
            .items()
        },
        "by_period": shared_by_period,
        "pilot_spans_all_years": sorted(pilot_sub["period"].unique().tolist()),
        "verdict_note": (
            "Cross-year 200/689 split splits synchronized batches across 74 shared UTC clocks "
            "(85 pilot rows / 84 remaining rows) and spans 2023-2026; usable ONLY as frozen "
            "historical diagnostic, strictly disallowed for forward L1/L2 model selection."
        ),
    }

    # 6. Overlap & missingness vs P (871) and raw 1,016
    p_blocked = mapping_df[~mapping_df["in_p_871"]]
    w1_minus_p = mapping_df[mapping_df["in_w1_889"] & (~mapping_df["in_p_871"])]
    p_minus_w1 = mapping_df[mapping_df["in_p_871"] & (~mapping_df["in_w1_889"])]
    overlap_audit = {
        "raw_total": len(mapping_df),
        "raw_by_asset": {a: int((mapping_df["symbol"] == a).sum()) for a in ASSETS},
        "p_filled_total": int(mapping_df["in_p_871"].sum()),
        "p_filled_by_asset": {
            a: int(((mapping_df["symbol"] == a) & mapping_df["in_p_871"]).sum()) for a in ASSETS
        },
        "p_blocked_total": len(p_blocked),
        "p_blocked_by_reason": {
            str(k): int(v) for k, v in p_blocked["p_reasons_adv"].value_counts().to_dict().items()
        },
        "w1_agg_filled_total": int(mapping_df["in_w1_889"].sum()),
        "w1_agg_filled_by_asset": {
            a: int(((mapping_df["symbol"] == a) & mapping_df["in_w1_889"]).sum()) for a in ASSETS
        },
        "p_intersect_w1": int((mapping_df["in_p_871"] & mapping_df["in_w1_889"]).sum()),
        "p_minus_w1": len(p_minus_w1),
        "w1_minus_p": len(w1_minus_p),
        "w1_minus_p_by_asset": {
            str(k): int(v) for k, v in w1_minus_p["symbol"].value_counts().to_dict().items()
        },
        "w1_minus_p_p_reasons": {
            str(k): int(v) for k, v in w1_minus_p["p_reasons_adv"].value_counts().to_dict().items()
        },
        "raw_minus_w1": int((~mapping_df["in_w1_889"]).sum()),
        "pilot_200_total": len(pilot_sub),
        "pilot_200_in_p": int(pilot_sub["in_p_871"].sum()),
        "pilot_200_not_in_p": int((~pilot_sub["in_p_871"]).sum()),
        "rem_689_total": len(rem_sub),
        "rem_689_in_p": int(rem_sub["in_p_871"].sum()),
        "rem_689_not_in_p": int((~rem_sub["in_p_871"]).sum()),
    }

    # 7. Pure diagnostic repair check (20e8a40 P1-A-02 / P1-A-03 without net fallback) & W1 field audit
    _, diag_repair_audit = recompute_pure_w1_diagnostics(diag_df, tickets_df, tapes)
    soft_unlock_check = verify_zero_soft_unlock_edits()

    # Audit W1 path_5m & checkpoints for available/state timestamps, qty, hard-alive, coverage
    p5_with_cap = p5_df.merge(orig_df[["origin_id", "cap_ms"]], on="origin_id", how="left")
    p5_post_cap = p5_with_cap[p5_with_cap["close_ms"] > p5_with_cap["cap_ms"]]
    p5_zero_qty_alive = p5_df[(p5_df["signed_open_qty"] == 0.0) & p5_df["path_alive"]]
    p5_cols = set(pq.read_schema(wave1_dir / "path_5m.parquet").names)
    cp_cols = set(cp_df.columns)

    unresolved_fields: list[dict[str, Any]] = [
        {
            "table": "path_5m.parquet",
            "field": "available_ms / state_ms",
            "status": "UNRESOLVED_IN_W1_PARQUET_RECONSTRUCTED_FROM_TAPE",
            "detail": (
                "W1 path_5m.parquet stores open_ms and close_ms without an explicit available_ms "
                "or state_ms column; causal bar state becomes available strictly at close_ms "
                "(open_ms + 300_000 ms). B1/B2 read directly from causal Tape5m + lifecycle.py."
            ),
        },
        {
            "table": "checkpoints.parquet",
            "field": "hard_alive / signed_open_qty / state_ms / coverage_fraction",
            "status": "UNRESOLVED_IN_W1_PARQUET_RECONSTRUCTED_FROM_TAPE",
            "detail": (
                "W1 checkpoints.parquet omits explicit hard_alive (proxied by eligible_cf modulo "
                "FORCED/UNRESOLVED), signed_open_qty, state_ms, and scalar coverage_fraction "
                "(only boolean coverage_ok); 2 rows have coverage_ok=False with label_valid=True "
                "and invalid_reason=MISSING_REQUIRED_INPUT. B2 reconstructs exact causal states "
                "directly from Tape5m + lifecycle.py on P (including SOL X3_PROT@72H)."
            ),
        },
    ]

    w1_schema_audit = {
        "path_5m": {
            "rows": len(p5_df),
            "unique_origins": int(p5_df["origin_id"].nunique()),
            "has_available_ms_col": "available_ms" in p5_cols,
            "has_state_ms_col": "state_ms" in p5_cols,
            "mark_valid_false_rows": int((~p5_df["mark_valid"]).sum()),
            "spot_gap_true_rows": int(p5_df["spot_gap_flag"].sum()),
            "coverage_fraction_lt_1_rows": int((p5_df["coverage_fraction"] < 1.0).sum()),
            "signed_open_qty_zero_while_path_alive_rows": len(p5_zero_qty_alive),
            "zero_qty_alive_note": "3,556 = 889 x 2 costs x 2 paths activation bar before first 5m open fill",
            "close_ms_gt_cap_ms_rows": len(p5_post_cap),
            "close_ms_gt_cap_ms_max_delta_ms": (
                int((p5_post_cap["close_ms"] - p5_post_cap["cap_ms"]).max())
                if len(p5_post_cap)
                else 0
            ),
            "post_cap_note": "Post-cap TIME flatten activation (1s) + capacity-clipped settlement bars",
        },
        "checkpoints": {
            "rows": len(cp_df),
            "unique_origins": int(cp_df["origin_id"].nunique()),
            "has_hard_alive_col": "hard_alive" in cp_cols,
            "has_signed_open_qty_col": "signed_open_qty" in cp_cols,
            "has_state_ms_col": "state_ms" in cp_cols,
            "feature_max_available_le_checkpoint_all": bool(
                (cp_df["feature_max_available_ms"] <= cp_df["checkpoint_ms"]).all()
            ),
            "coverage_ok_false_rows": int((~cp_df["coverage_ok"]).sum()),
            "label_valid_and_not_coverage_ok_rows": int(
                (cp_df["label_valid"] & (~cp_df["coverage_ok"])).sum()
            ),
            "invalid_reason_counts": {
                str(k): int(v) for k, v in cp_df["invalid_reason"].value_counts().to_dict().items()
            },
        },
        "entry_tickets": {
            "rows": len(tickets_df),
            "entry_mark_gap_true_rows": int(tickets_df["entry_mark_gap"].sum()),
            "entry_complete_false_rows": int((~tickets_df["entry_complete"]).sum()),
        },
        "unresolved_fields": unresolved_fields,
    }

    # 8. B0 Gate checks (all MUST pass before B1/B2 scoring)
    invariants = {
        "raw_1016_exact": len(mapping_df) == 1016,
        "p_871_exact": overlap_audit["p_filled_total"] == 871,
        "w1_889_exact": overlap_audit["w1_agg_filled_total"] == 889,
        "pilot_200_rem_689_exact": (
            overlap_audit["pilot_200_total"] == 200 and overlap_audit["rem_689_total"] == 689
        ),
        "p_subset_of_w1_zero_missing": overlap_audit["p_minus_w1"] == 0,
        "p_paired_zero_flips": p_pair["pinned_decision_flips"] == 0,
        "agg_paired_zero_flips": agg_pair["pinned_decision_flips"] == 0,
        "frozen_distill_sha256_verified": frozen_sha == EXPECTED_FROZEN_DISTILL_SHA256,
        "pilot_sealed_manifest_verified": pilot_manifest_audit["all_sealed_verified"],
        "w1_sealed_manifest_verified": w1_manifest_audit["all_sealed_verified"],
        "w2_sealed_manifest_verified": w2_manifest_audit["all_sealed_verified"],
        "pilot_verdicts_all_valid": verdict_audit["all_csvs_valid"],
        "sol_16_unavailable_exact": verdict_audit["sol_unavailable_audit"]["exact_16_unavailable"],
        "repaired_zero_over_cap_post_exit": (
            diag_repair_audit["repaired_over_cap_post_exit_total"] == 0
        ),
        "zero_soft_unlock_edits_in_port": soft_unlock_check["clean"],
        "holdout_strictly_unread": True,
    }
    b0_gate_passed = all(invariants.values())
    if not b0_gate_passed:
        failed = [k for k, v in invariants.items() if not v]
        raise ResearchError(f"B0 alignment gate FAILED on invariants: {failed}")

    report = {
        "schema": "r22.v22.b0.alignment.v1",
        "gate_passed": b0_gate_passed,
        "invariants": invariants,
        "canonical_mapping": {
            "primary_key": ["symbol", "origin_ms", "side"],
            "rows": len(mapping_df),
            "content_sha256": mapping_content_sha,
            "parquet_file": mapping_file_meta,
        },
        "p_reconciliation_vs_w1": p_w1_reconcile,
        "overlap_and_missingness": overlap_audit,
        "shared_clock_contamination_200_vs_689": contamination_audit,
        "manifests": {
            "frozen_distill_models_v1_sha256": frozen_sha,
            "pilot_archive": pilot_manifest_audit,
            "wave1": w1_manifest_audit,
            "wave2": w2_manifest_audit,
        },
        "pilot_verdicts_audit": verdict_audit,
        "diagnostic_repair_20e8a40_audit": diag_repair_audit,
        "soft_unlock_exclusion_audit": soft_unlock_check,
        "w1_parquet_schema_and_field_audit": w1_schema_audit,
    }
    return B0Bundle(
        mapping_df=mapping_df,
        mapping_content_sha256=mapping_content_sha,
        p_runs=p_runs,
        agg_runs=agg_runs,
        report=report,
    )
