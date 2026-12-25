"""H6R2 two-layer 2.5%/5x revalidation: Layer A (saved-intent L3 replay) and Layer B (label drift + core-arm refit)."""

from __future__ import annotations

import gc
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ResearchError
from .s2_h6_data import ASSETS, END, PURGE
from .s2_h6_model import YEARS, selected
from .s2_h6_paths import MENU
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    OOS_START_MS,
    V15_PURGE_MS,
    X0_12H,
    X0_24H,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3Signal, run_l3_account
from .s2_v15_exec_tape import build_clock_grid_4h, load_dev_tape
from .s2_v15_exit_eval import leave_best_week_out_lead
from .s2_v15_policy_data import load_x0, populations, released
from .s2_v15_policy_evaluation import COSTS, contrast, shifts
from .s2_v15_policy_fit import fit_arm, mature
from .s2_v15_policy_model import IDS24
from .s2_v15_risk_reval_contracts import (
    BASELINE_H6R2_DIR,
    BASELINE_SHARED_X0_DIR,
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    extract_baseline_l3_summary,
    summarize_l3_risk_diagnostics,
)
from .s2_v15_risk_reval_exit import ensure_x0_25_5x_cache

CORE_H6R2_ARMS: tuple[str, ...] = ("H5", "MECH", "FUSION")
LAYER_A_POLICIES: tuple[str, ...] = (
    "H5/lower",
    "FUSION/lower",
    "FUSION/lower_gate",
    "FUSION/calibrated",
    "H5/raw",
)
_ACTION_SPECS = {2: (1, X0_12H), 3: (1, X0_24H), 6: (-1, X0_12H), 7: (-1, X0_24H)}
_ACTIVE_COLS_12_24: tuple[int, ...] = (2, 3, 6, 7)
_ALL_COLS_12_24: tuple[int, ...] = (0, 2, 3, 6, 7)


def _load_saved_h6r2_intents(
    asset: str,
    *,
    h6r2_dir: Path = BASELINE_H6R2_DIR,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Load saved 0h OOS intent vectors for Layer A replay + CASH/MOMENTUM peers."""
    times_parts: list[np.ndarray] = []
    pol_parts: dict[str, list[np.ndarray]] = {
        k: [] for k in (*LAYER_A_POLICIES, "CASH", "MOMENTUM")
    }
    for yr in YEARS:
        h5_path = h6r2_dir / f"{asset}_0h_{yr}_H5.npz"
        fus_path = h6r2_dir / f"{asset}_0h_{yr}_FUSION.npz"
        with np.load(h5_path, allow_pickle=False) as fh_h5, np.load(
            fus_path, allow_pickle=False
        ) as fh_fus:
            t_h5 = np.asarray(fh_h5["time"], dtype=np.int64)
            t_fus = np.asarray(fh_fus["time"], dtype=np.int64)
            if not np.array_equal(t_h5, t_fus):
                raise ResearchError(f"Saved H5 vs FUSION timestamp mismatch for {asset} {yr}")
            times_parts.append(t_h5)
            pol_parts["H5/lower"].append(np.asarray(fh_h5["lower"], dtype=np.int64))
            pol_parts["H5/raw"].append(np.asarray(fh_h5["raw"], dtype=np.int64))
            pol_parts["CASH"].append(np.asarray(fh_h5["CASH"], dtype=np.int64))
            pol_parts["MOMENTUM"].append(np.asarray(fh_h5["MOMENTUM"], dtype=np.int64))
            pol_parts["FUSION/lower"].append(np.asarray(fh_fus["lower"], dtype=np.int64))
            pol_parts["FUSION/lower_gate"].append(np.asarray(fh_fus["lower_gate"], dtype=np.int64))
            pol_parts["FUSION/calibrated"].append(np.asarray(fh_fus["calibrated"], dtype=np.int64))
    return np.concatenate(times_parts), {k: np.concatenate(v) for k, v in pol_parts.items()}


def _signals_from_actions(grid, times: np.ndarray, actions: np.ndarray) -> list[L3Signal]:
    pos_map = {int(t): idx for idx, t in enumerate(grid.time.tolist())}
    sigs: list[L3Signal] = []
    for t_ms, act in zip(times.tolist(), actions.tolist(), strict=True):
        if act == 0:
            continue
        row = pos_map.get(int(t_ms))
        if row is None:
            raise ResearchError(f"Timestamp {t_ms} missing in 4H clock grid")
        side, spec = _ACTION_SPECS[int(act)]
        sigs.append(
            L3Signal(
                decision_ms=int(grid.time[row]),
                bar_idx=int(grid.bar_idx[row]),
                side=side,
                exit_spec=spec,
                atr_4h=grid.atr_4h_dec[row],
            )
        )
    return sigs


def run_h6r2_layer_a(
    *,
    assets: tuple[str, ...] = ASSETS,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    h6r2_dir: Path = BASELINE_H6R2_DIR,
) -> dict[str, Any]:
    """Layer A: Replay saved 0h H6R2 OOS intents directly under 2.5%/5x via run_l3_account."""
    t0 = time.monotonic()
    out_assets: dict[str, Any] = {}

    for asset in assets:
        check_host_memory()
        times, pol_actions = _load_saved_h6r2_intents(asset, h6r2_dir=h6r2_dir)
        econ_10 = json.loads((h6r2_dir / f"{asset}_0h_economics.json").read_text(encoding="utf-8"))
        tape, _ = load_dev_tape(asset)
        grid = build_clock_grid_4h(tape, shift_hours=0)
        path_base = make_v15_path(asset, cost=BASE_PROXY_COST, config=config)
        path_adv = make_v15_path(asset, cost=ADVERSE_PROXY_COST, config=config)

        l3_res: dict[str, dict[str, Any]] = {"BASE_PROXY": {}, "ADVERSE_PROXY": {}}
        for pname, acts in pol_actions.items():
            sigs = _signals_from_actions(grid, times, acts)
            for cname, path_c in (("BASE_PROXY", path_base), ("ADVERSE_PROXY", path_adv)):
                l3_res[cname][pname] = run_l3_account(
                    tape,
                    sigs,
                    path_c,
                    policy_name=f"{pname}:{cname}",
                    start_ms=OOS_START_MS,
                    engine="fast",
                )

        cash_wk = {c: l3_res[c]["CASH"].weekly_returns for c in ("BASE_PROXY", "ADVERSE_PROXY")}
        mom_wk = {c: l3_res[c]["MOMENTUM"].weekly_returns for c in ("BASE_PROXY", "ADVERSE_PROXY")}

        pol_out: dict[str, Any] = {}
        for pname in (*LAYER_A_POLICIES, "MOMENTUM", "CASH"):
            p_base = l3_res["BASE_PROXY"][pname]
            p_adv = l3_res["ADVERSE_PROXY"][pname]
            base_econ = econ_10.get(pname)
            pol_out[pname] = {
                "reval_25_5x": {
                    "BASE_PROXY": summarize_l3_risk_diagnostics(p_base, path=path_base, config=config),
                    "ADVERSE_PROXY": summarize_l3_risk_diagnostics(p_adv, path=path_adv, config=config),
                    "adverse_lead_vs_CASH": leave_best_week_out_lead(
                        p_adv.weekly_returns, cash_wk["ADVERSE_PROXY"]
                    ),
                    "adverse_lead_vs_MOMENTUM": leave_best_week_out_lead(
                        p_adv.weekly_returns, mom_wk["ADVERSE_PROXY"]
                    ),
                },
                "baseline_10_3x": (
                    {
                        c: extract_baseline_l3_summary(base_econ[c]["L3"])
                        for c in ("BASE_PROXY", "ADVERSE_PROXY")
                    }
                    if base_econ
                    else None
                ),
            }
        out_assets[asset] = pol_out
        gc.collect()
    return {
        "runtime_s": round(time.monotonic() - t0, 2),
        "config": config.as_dict(),
        "assets": out_assets,
    }


def _load_x0_25_5x_for_policy(
    asset: str,
    times: np.ndarray,
    closes: np.ndarray,
    *,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
) -> dict[str, Any]:
    """Load 2.5%/5x 0h X0(12H, 24H) cache sliced to match released H6 OOS clocks."""
    arrays, _ = ensure_x0_25_5x_cache(asset, cache_dir=cache_dir, config=config)
    t = arrays["time"]
    n = int(np.searchsorted(t, END - PURGE))
    if n != len(times) or not np.array_equal(t[:n], times):
        raise ResearchError(f"2.5%/5x X0 timestamp mismatch for {asset}")
    if not np.array_equal(arrays["prior_close"][:n], closes[:n]):
        raise ResearchError(f"2.5%/5x X0 prior_close mismatch for {asset}")
    data: dict[str, Any] = {k: arrays[k][:n] for k in arrays if k != "actions"}
    ok = data["valid"] & ~data["unresolved_tail"][:, _ALL_COLS_12_24].any(axis=1)
    for key in ("base_net_r", "adverse_net_r"):
        r = data[key][ok][:, _ALL_COLS_12_24]
        if not np.isfinite(r).all():
            raise ResearchError(f"Non-finite 2.5%/5x X0 return in {key} for {asset}")
    data["contract_ms"] = max(PURGE, V15_PURGE_MS)
    return data


def compute_x0_label_drift(
    d_25: Mapping[str, Any],
    d_10: Mapping[str, Any],
    *,
    tol_r: float = 1e-6,
) -> dict[str, Any]:
    """Measure exact L2 label drift between 2.5%/5x and 1%/3x X0 caches on 12H/24H columns."""
    ok = np.asarray(d_25["valid"], dtype=bool) & np.asarray(d_10["valid"], dtype=bool)
    n_valid = int(ok.sum())
    if n_valid == 0:
        raise ResearchError("Zero overlapping valid clocks for X0 label drift comparison")

    drift_out: dict[str, Any] = {"valid_clocks": n_valid, "tol_r": tol_r}
    for cost_key in ("base_net_r", "adverse_net_r"):
        a25 = np.asarray(d_25[cost_key][ok][:, _ACTIVE_COLS_12_24], dtype=np.float64)
        a10 = np.asarray(d_10[cost_key][ok][:, _ACTIVE_COLS_12_24], dtype=np.float64)
        diff = a25 - a10
        abs_diff = np.abs(diff)
        row_has_drift = (abs_diff > tol_r).any(axis=1)

        per_action: dict[str, Any] = {}
        for j, col in enumerate(_ACTIVE_COLS_12_24):
            act_name = MENU[col]
            ad = abs_diff[:, j]
            sd = diff[:, j]
            gt = ad > tol_r
            per_action[act_name] = {
                "clocks_diff_gt_tol": int(gt.sum()),
                "frac_diff_gt_tol": float(gt.mean()),
                "max_abs_delta_r": float(ad.max()),
                "mean_abs_delta_r": float(ad.mean()),
                "mean_signed_delta_r": float(sd.mean()),
            }
        drift_out[cost_key] = {
            "clocks_any_action_diff_gt_tol": int(row_has_drift.sum()),
            "frac_clocks_any_diff_gt_tol": float(row_has_drift.mean()),
            "cell_count_diff_gt_tol": int((abs_diff > tol_r).sum()),
            "max_abs_delta_r": float(abs_diff.max()),
            "mean_abs_delta_r": float(abs_diff.mean()),
            "mean_signed_delta_r": float(diff.mean()),
            "by_action": per_action,
        }
    return drift_out


def _l2_12_24(
    d: Mapping[str, Any],
    idx: np.ndarray,
    valid: np.ndarray,
    actions: np.ndarray,
    cost: str,
    rho: np.ndarray,
    pop: Mapping[str, np.ndarray],
    peers: Mapping[str, np.ndarray],
) -> dict[str, Any]:
    """L2 paired evaluation on 12H/24H columns matching s2_v15_policy_evaluation.l2."""
    t = d["time"][idx]
    r = d[COSTS[cost]][idx]
    feasible = d["feasible"][idx]
    value = selected(r, actions)
    null, complete = shifts(t, actions)
    dest = np.arange(len(t))
    ok = feasible[dest, null] | (null == 0)
    rotated = np.where(ok, r[dest, null], 0.0)
    common = valid & complete
    if not common.any() or not np.isfinite(rotated[:, common]).all():
        raise ResearchError("Missing ACTIVITY_MATCHED support in H6R2 L2")
    means = rotated[:, common].mean(1)
    actual = value[common].mean()
    ext = valid & np.isin(actions, IDS24)
    a = actions[ext]
    delta = r[ext, a] - r[ext, a - 1]
    b = d["blocked_slots"][idx]
    charge = rho[ext] * (b[ext, a] - b[ext, a - 1])
    return {
        "paired": {
            name: contrast(t[valid], (value - selected(r, p))[valid])
            for name, p in peers.items()
        },
        "net": contrast(t[valid], value[valid]),
        "shares": {MENU[k]: float((actions == k).mean()) for k in _ALL_COLS_12_24},
        "scheduled": len(t),
        "valid": int(valid.sum()),
        "common": int(common.sum()),
        "nonfills": int((valid & (actions != 0) & ~selected(d["filled"][idx], actions)).sum()),
        "extensions": {
            "n": len(delta),
            "increment_r": float(delta.sum()),
            "slot_charge": float(charge.sum()),
            "net": contrast(t[ext], delta - charge),
        },
        "subsets": {
            name: {
                "scheduled": int(mask.sum()),
                "nonflat": int((mask & (actions != 0)).sum()),
                "net": contrast(t[valid & mask], value[valid & mask]),
            }
            for name, mask in pop.items()
        },
        "shift_range": [float(means.min()), float(means.max())],
        "rank": 1 + int((means > actual).sum()),
        "common_net": float(actual),
        "shift_lift": contrast(t[common], (value - rotated.mean(0))[common]),
    }


def _core_parents(name: str) -> list[str]:
    if "/" not in name:
        return []
    arm, rule = name.split("/")
    result = []
    if rule.endswith("_gate"):
        result.append(arm + "/" + rule.removesuffix("_gate"))
    if rule.startswith(("tree", "lower")):
        result.append(arm + "/" + rule.replace("tree", "ridge").replace("lower", "ridge"))
    if arm in ("MECH", "FUSION"):
        result.append(("H5" if arm == "MECH" else "MECH") + "/" + rule)
    return result


def run_h6r2_layer_b(
    *,
    assets: tuple[str, ...] = ASSETS,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
) -> dict[str, Any]:
    """Layer B: Measure 2.5%/5x X0 label drift vs 1%/3x and refit H5/MECH/FUSION on 0h."""
    t0 = time.monotonic()
    out_assets: dict[str, Any] = {}
    any_screen_pass = False
    all_rho_zero = True

    for asset in assets:
        check_host_memory()
        times, closes, features = released(asset, 0)
        d_10 = load_x0(BASELINE_SHARED_X0_DIR, f"{asset}_0h.npz", times, closes)
        d_25 = _load_x0_25_5x_for_policy(
            asset, times, closes, cache_dir=cache_dir, config=config
        )
        f = {k: v[: len(d_25["time"])] for k, v in features.items()}
        drift = compute_x0_label_drift(d_25, d_10)

        # Fit core arms (H5, MECH, FUSION) with Ridge vs HistGBDT on 0h
        all_actions: dict[str, np.ndarray] = {}
        all_rho_parts: list[np.ndarray] = []
        idx_parts: list[np.ndarray] = []
        rho_by_fold: dict[str, Any] = {}
        model_choice_by_arm: dict[str, dict[str, Any]] = {}

        for arm in CORE_H6R2_ARMS:
            actions: dict[str, list[np.ndarray]] = {}
            model_choice_by_arm[arm] = {}
            for year, test, signals, _estimates, info in fit_arm(d_25, f, arm):
                rho = info["charge"]["rho"]
                if rho != 0.0:
                    all_rho_zero = False
                if arm == "H5":
                    all_rho_parts.append(np.full(len(test), rho))
                    idx_parts.append(test)
                    rho_by_fold[str(year)] = info["charge"]
                model_choice_by_arm[arm][str(year)] = {
                    "family": info["family"],
                    "fixed_h": info["fixed_h"],
                    "penalty": info["penalty"],
                    "tree_minus_ridge": info["tree_minus_ridge"],
                }
                for key, value in signals.items():
                    name = key if key.isupper() else f"{arm}/{key}"
                    actions.setdefault(name, []).append(value)
            all_actions.update({k: np.concatenate(v) for k, v in actions.items()})

        idx = np.concatenate(idx_parts)
        rho_vec = np.concatenate(all_rho_parts)
        oos_times = d_25["time"][idx]
        valid = mature(d_25, END)[idx]
        pop = {k: v[idx] for k, v in populations(f).items()}
        peers = [k for k in all_actions if "/" not in k]

        tape, _ = load_dev_tape(asset)
        grid = build_clock_grid_4h(tape, shift_hours=0)
        path_base = make_v15_path(asset, cost=BASE_PROXY_COST, config=config)
        path_adv = make_v15_path(asset, cost=ADVERSE_PROXY_COST, config=config)

        # Replay L3 accounts (memoized by action byte vector)
        accounts_by_cost: dict[str, dict[str, dict[str, Any]]] = {}
        for cname, path_c in (("BASE_PROXY", path_base), ("ADVERSE_PROXY", path_adv)):
            memo: dict[bytes, dict[str, Any]] = {}
            acc_map: dict[str, dict[str, Any]] = {}
            for name, acts in all_actions.items():
                key = acts.tobytes()
                if key not in memo:
                    sigs = _signals_from_actions(grid, oos_times, acts)
                    l3_res = run_l3_account(
                        tape,
                        sigs,
                        path_c,
                        policy_name=f"{name}:{cname}",
                        start_ms=OOS_START_MS,
                        engine="fast",
                    )
                    memo[key] = {
                        "diag": summarize_l3_risk_diagnostics(l3_res, path=path_c, config=config),
                        "weekly_returns": l3_res.weekly_returns,
                        "mark_gap_exposed_trades": len(l3_res.mark_gap_exposed_trades),
                    }
                acc_map[name] = memo[key]
            accounts_by_cost[cname] = acc_map

        # Evaluate full economic screen per learned policy
        arms_out: dict[str, Any] = {}
        passing_policies: list[str] = []
        for name, acts in all_actions.items():
            if "/" not in name:
                arms_out[name] = {
                    c: {"L3": accounts_by_cost[c][name]["diag"]} for c in COSTS
                }
                continue
            arm, rule = name.split("/")
            fixed = arm + ("/fixed12_gate" if rule.endswith("_gate") else "/fixed12")
            compare = sorted(set(peers + _core_parents(name) + [fixed]))
            pol_row: dict[str, Any] = {}
            for cname in COSTS:
                l2_res = _l2_12_24(
                    d_25,
                    idx,
                    valid,
                    acts,
                    cname,
                    rho_vec,
                    pop,
                    {k: all_actions[k] for k in compare},
                )
                l3_acc = accounts_by_cost[cname][name]
                leads = {
                    k: leave_best_week_out_lead(
                        l3_acc["weekly_returns"], accounts_by_cost[cname][k]["weekly_returns"]
                    )
                    for k in compare
                }
                pol_row[cname] = {
                    "L2": l2_res,
                    "L3": l3_acc["diag"],
                    "lead": leads,
                    "mark_gap_exposed_trades": l3_acc["mark_gap_exposed_trades"],
                }

            adv = pol_row["ADVERSE_PROXY"]
            parent_gains = {
                k: adv["L2"]["paired"][k]["7d"]["mean"] > 0
                and adv["lead"][k]["full_return_lead"] > 0
                for k in _core_parents(name)
                if not np.array_equal(all_actions[k], acts)
                or not (rule.startswith("lower") and k.startswith(arm + "/ridge"))
            }
            drop_ext = any(
                pol_row[c]["L2"]["extensions"]["n"] > 0
                and (
                    pol_row[c]["L2"]["extensions"]["increment_r"]
                    <= pol_row[c]["L2"]["extensions"]["slot_charge"]
                    or pol_row[c]["lead"][fixed]["full_return_lead"] < 0
                )
                for c in COSTS
            )
            lift = adv["L2"]["shift_lift"]["7d"]
            passes = bool(
                rule.startswith(("lower", "ridge", "fixed12"))
                and all(parent_gains.values())
                and not drop_ext
                and lift["se"] is not None
                and lift["mean"] > lift["se"]
                and all(adv["lead"][p]["lbwo_return_lead"] > 0 for p in peers)
                and all(
                    pol_row[c]["L2"]["net"]["7d"]["mean"] > 0
                    and pol_row[c]["L2"]["shift_lift"]["7d"]["mean"] > 0
                    and not pol_row[c]["mark_gap_exposed_trades"]
                    and all(pol_row[c]["lead"][p]["full_return_lead"] > 0 for p in peers)
                    for c in COSTS
                )
            )
            if passes:
                passing_policies.append(name)
                any_screen_pass = True

            pol_row["parent_gains"] = parent_gains
            pol_row["drop_extension"] = drop_ext
            pol_row["passes_economic_screen"] = passes
            arms_out[name] = pol_row

        out_assets[asset] = {
            "label_drift_vs_10_3x": drift,
            "rho_by_fold": rho_by_fold,
            "all_rho_zero": all(v["zero"] for v in rho_by_fold.values()),
            "model_choice_by_arm": model_choice_by_arm,
            "passing_policies": passing_policies,
            "passing_count": len(passing_policies),
            "cash_remains_incumbent": len(passing_policies) == 0,
            "arms": arms_out,
        }
        del d_10, d_25, f, tape, grid, accounts_by_cost
        gc.collect()

    return {
        "runtime_s": round(time.monotonic() - t0, 2),
        "config": config.as_dict(),
        "all_rho_zero_across_assets": all_rho_zero,
        "any_learned_policy_clears_screen": any_screen_pass,
        "cash_remains_incumbent": not any_screen_pass,
        "assets": out_assets,
    }


def run_h6r2_revalidation(
    *,
    assets: tuple[str, ...] = ASSETS,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
) -> dict[str, Any]:
    """Run both Layer A and Layer B H6R2 revalidations."""
    layer_a = run_h6r2_layer_a(assets=assets, config=config)
    layer_b = run_h6r2_layer_b(assets=assets, config=config, cache_dir=cache_dir)
    return {
        "layer_a_saved_intent_replay": layer_a,
        "layer_b_refit_and_drift": layer_b,
    }


__all__ = [
    "CORE_H6R2_ARMS",
    "LAYER_A_POLICIES",
    "compute_x0_label_drift",
    "run_h6r2_layer_a",
    "run_h6r2_layer_b",
    "run_h6r2_revalidation",
]
