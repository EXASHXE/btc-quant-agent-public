"""Standardized Strategy Profile & Multi-Tier Capacity Analyzer (read-only, deterministic).

Consumes R2-style evidence bundles (``swarm_r2_results.json``, optional
``correlation_matrix.json``, and optional ``SWARM_R2_LEDGER.jsonl``) without mutating
inputs and emits byte-identical ``strategy_profiles.json`` (``STRATEGY_PROFILE_V1``)
and ``STRATEGY_PROFILES.md``.
"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "STRATEGY_PROFILE_V1"
SUBPERIOD_ORDER: tuple[str, ...] = ("2022", "2023", "2024", "2025H1", "2025H2", "2026Q1")
CAPACITY_TIERS: tuple[float, ...] = (5000.0, 1000.0, 500.0)
COST_SCENARIOS: tuple[str, ...] = ("10bp", "15bp", "2xF")
SKIP_RATE_THRESHOLD_PCT = 5.0
PRIMARY_CAPITAL = 5000.0
PRIMARY_SCENARIO = "10bp"


def _finite_float(value: Any, *, digits: int | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return round(f, digits) if digits is not None else f


def _finite_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return int(f)


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite floats with None for strict RFC 8259 JSON."""
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, int):
        return obj
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _pct(num: int | None, den: int | None) -> float | None:
    if num is None or den is None or den <= 0:
        return None
    return _finite_float(100.0 * num / den, digits=2)


def _skip_metrics(skip_info: Any) -> dict[str, Any]:
    if not isinstance(skip_info, dict):
        return {
            "total": None,
            "skipped": None,
            "skip_rate_pct": None,
            "btc_total": None,
            "btc_skipped": None,
            "btc_skip_rate_pct": None,
            "nonbtc_total": None,
            "nonbtc_skipped": None,
            "nonbtc_skip_rate_pct": None,
        }
    total = _finite_int(skip_info.get("total"))
    skipped = _finite_int(skip_info.get("skipped"))
    btc_total = _finite_int(skip_info.get("btc_total"))
    btc_skipped = _finite_int(skip_info.get("btc_skipped"))
    nonbtc_total = _finite_int(skip_info.get("nonbtc_total"))
    nonbtc_skipped = _finite_int(skip_info.get("nonbtc_skipped"))
    return {
        "total": total,
        "skipped": skipped,
        "skip_rate_pct": _pct(skipped, total),
        "btc_total": btc_total,
        "btc_skipped": btc_skipped,
        "btc_skip_rate_pct": _pct(btc_skipped, btc_total),
        "nonbtc_total": nonbtc_total,
        "nonbtc_skipped": nonbtc_skipped,
        "nonbtc_skip_rate_pct": _pct(nonbtc_skipped, nonbtc_total),
    }


def _match_plateau_key(
    candidate_id: str,
    strategy: str | None,
    plateau_summary: dict[str, Any],
) -> str | None:
    if not plateau_summary:
        return None
    keys = sorted(plateau_summary.keys(), key=lambda k: (-len(k), k))
    if candidate_id in plateau_summary:
        return candidate_id
    # Strip standard PK_B<n>_ prefix when present.
    parts = candidate_id.split("_", 2)
    tail = parts[2] if len(parts) == 3 and parts[0] == "PK" and parts[1].startswith("B") else candidate_id
    if tail in plateau_summary:
        return tail
    # Handle shorthand suffixes like PK_B3_R2N202_ES -> R2N202_ETHSOL.
    if tail.endswith("_ES"):
        alt = tail[:-3] + "_ETHSOL"
        if alt in plateau_summary:
            return alt
    for key in keys:
        if tail == key or key in tail or (strategy and key == strategy):
            return key
    return None


def _match_corr_key(candidate_id: str, corr_keys: set[str]) -> str | None:
    if candidate_id in corr_keys:
        return candidate_id
    if f"{candidate_id}_FULL" in corr_keys:
        return f"{candidate_id}_FULL"
    return None


def _find_b1_anchor(corr_keys: list[str]) -> str | None:
    if "PK_B1_S2503_VETO" in corr_keys:
        return "PK_B1_S2503_VETO"
    for key in sorted(corr_keys):
        if "B1" in key:
            return key
    return min(corr_keys) if corr_keys else None


def _count_ledger_rows(ledger_path: Path | None) -> dict[str, Any]:
    if ledger_path is None:
        return {"present": False, "row_count": None, "unique_run_ids": None, "stage_counts": {}}
    row_count = 0
    run_ids: set[str] = set()
    stage_counts: dict[str, int] = {}
    with ledger_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            row_count += 1
            rec = json.loads(text)
            if isinstance(rec, dict):
                rid = rec.get("run_id")
                if isinstance(rid, str):
                    run_ids.add(rid)
                stage = str(rec.get("stage", "UNKNOWN"))
                stage_counts[stage] = stage_counts.get(stage, 0) + 1
    return {
        "present": True,
        "row_count": row_count,
        "unique_run_ids": len(run_ids),
        "stage_counts": dict(sorted(stage_counts.items())),
    }


def _row_metrics(row: dict[str, Any] | None) -> dict[str, Any]:
    mx = row.get("metrics_x", {}) if isinstance(row, dict) else {}
    if not isinstance(mx, dict):
        mx = {}
    return {
        "valid": bool(mx.get("valid")) if "valid" in mx else None,
        "net_pct": _finite_float(mx.get("net_pct"), digits=2),
        "net_pnl_usdt": _finite_float(mx.get("net_pnl_usdt"), digits=2),
        "sharpe": _finite_float(mx.get("sharpe"), digits=3),
        "peak_dd_pct": _finite_float(mx.get("peak_dd_pct"), digits=2),
        "fixed_dd_pct": _finite_float(mx.get("fixed_dd_pct"), digits=2),
        "r_over_peak_dd": _finite_float(mx.get("r_over_peak_dd"), digits=2),
        "be_bps": _finite_float(mx.get("be_bps"), digits=2),
        "peak_lev": _finite_float(mx.get("peak_lev"), digits=3),
        "w1d_pct": _finite_float(mx.get("w1d_pct"), digits=2),
        "w7d_pct": _finite_float(mx.get("w7d_pct"), digits=2),
        "max_uw_days": _finite_int(mx.get("max_uw_days")),
        "min_headroom_usdt": _finite_float(mx.get("min_headroom_usdt"), digits=2),
        "n_fills": _finite_int(mx.get("n_fills")),
        "n_episodes": _finite_int(mx.get("n_episodes")),
    }


def _tier_key(cap: float) -> str:
    return str(int(cap)) if float(cap).is_integer() else f"{cap:g}"


def _build_profile(
    candidate_id: str,
    rows: list[dict[str, Any]],
    *,
    plateau_summary: dict[str, Any],
    pairwise_corr: dict[str, dict[str, Any]],
    tail_corr: dict[str, dict[str, Any]],
    worst_5pct_means: dict[str, Any],
    b1_anchor: str | None,
) -> dict[str, Any]:
    # Always prefer scope == "FULL" (or missing scope on minimal fixtures) so
    # windowed sub-runs (Early/Mid/Recent) never overwrite full-sample metrics.
    full_rows = [r for r in rows if r.get("scope") in (None, "", "FULL")]
    eligible_rows = full_rows if full_rows else rows

    by_cap_scen: dict[tuple[float, str], dict[str, Any]] = {}
    for row in eligible_rows:
        cap = _finite_float(row.get("capital_usdt"))
        scen = str(row.get("scenario", PRIMARY_SCENARIO))
        if cap is not None:
            by_cap_scen[(cap, scen)] = row

    canonical_5k_row = by_cap_scen.get((PRIMARY_CAPITAL, PRIMARY_SCENARIO))
    has_canonical_5k = canonical_5k_row is not None
    anchor_row = canonical_5k_row
    if anchor_row is None:
        # Fall back deterministically to highest capital at 10bp, then first eligible row.
        ten_bp = sorted(
            ((cap, r) for (cap, scen), r in by_cap_scen.items() if scen == PRIMARY_SCENARIO),
            key=lambda item: -item[0],
        )
        anchor_row = ten_bp[0][1] if ten_bp else eligible_rows[0]

    anchor_mx = anchor_row.get("metrics_x", {}) if isinstance(anchor_row.get("metrics_x"), dict) else {}
    primary = _row_metrics(anchor_row)
    primary_cap = _finite_float(anchor_row.get("capital_usdt")) or PRIMARY_CAPITAL

    cost_stress: dict[str, Any] = {}
    for scen in COST_SCENARIOS:
        srow = by_cap_scen.get((primary_cap, scen))
        if srow is not None:
            sm = _row_metrics(srow)
            cost_stress[scen] = {
                "valid": sm["valid"],
                "net_pct": sm["net_pct"],
                "sharpe": sm["sharpe"],
                "peak_dd_pct": sm["peak_dd_pct"],
                "be_bps": sm["be_bps"],
            }
        else:
            cost_stress[scen] = None

    raw_sub = anchor_mx.get("subperiods", {}) if isinstance(anchor_mx.get("subperiods"), dict) else {}
    subperiod_heatmap = {
        sp: _finite_float(raw_sub.get(sp), digits=2) for sp in SUBPERIOD_ORDER
    }

    base_net_5k = primary["net_pct"] if has_canonical_5k else None
    base_sh_5k = primary["sharpe"] if has_canonical_5k else None
    threshold_dec = Decimal(str(SKIP_RATE_THRESHOLD_PCT))
    cap_entries: dict[str, Any] = {}
    viable_caps: list[float] = []
    for cap in CAPACITY_TIERS:
        crow = by_cap_scen.get((cap, PRIMARY_SCENARIO))
        key = _tier_key(cap)
        if crow is None:
            cap_entries[key] = None
            continue
        cmx = crow.get("metrics_x", {}) if isinstance(crow.get("metrics_x"), dict) else {}
        cm = _row_metrics(crow)
        skip = _skip_metrics(cmx.get("skip_info"))
        net_delta = (
            _finite_float(cm["net_pct"] - base_net_5k, digits=2)
            if (cm["net_pct"] is not None and base_net_5k is not None)
            else None
        )
        sh_delta = (
            _finite_float(cm["sharpe"] - base_sh_5k, digits=3)
            if (cm["sharpe"] is not None and base_sh_5k is not None)
            else None
        )
        cap_entries[key] = {
            "capital_usdt": cap,
            "valid": cm["valid"],
            "net_pct": cm["net_pct"],
            "sharpe": cm["sharpe"],
            "peak_dd_pct": cm["peak_dd_pct"],
            "be_bps": cm["be_bps"],
            "net_delta_vs_5000_pct": net_delta,
            "sharpe_delta_vs_5000": sh_delta,
            "min_headroom_usdt": cm["min_headroom_usdt"],
            "skip_info": skip,
        }
        tot = skip["total"]
        sk = skip["skipped"]
        skip_ok = (
            tot is not None
            and tot > 0
            and sk is not None
            and sk >= 0
            and (Decimal(sk) * Decimal("100") <= Decimal(tot) * threshold_dec)
        )
        if cm["valid"] is True and skip_ok:
            viable_caps.append(cap)

    min_viable = min(viable_caps) if viable_caps else None

    net_pnl = _finite_float(anchor_mx.get("net_pnl_usdt"), digits=2)
    ex_top3 = _finite_float(anchor_mx.get("ex_top3_usdt"), digits=2)
    ex_top3_ratio = (
        _finite_float(100.0 * ex_top3 / net_pnl, digits=2)
        if (ex_top3 is not None and net_pnl is not None and net_pnl > 0.0)
        else None
    )
    top3_share = (
        _finite_float(100.0 * (net_pnl - ex_top3) / net_pnl, digits=2)
        if (ex_top3 is not None and net_pnl is not None and net_pnl > 0.0)
        else None
    )

    strategy = str(anchor_row.get("strategy", ""))
    pk = _match_plateau_key(candidate_id, strategy, plateau_summary)
    pdoc = plateau_summary.get(pk, {}) if (pk and isinstance(plateau_summary.get(pk), dict)) else {}
    h2_mm = pdoc.get("h2_min_max")
    q1_mm = pdoc.get("q1_min_max")
    concentration_and_plateau = {
        "net_pnl_usdt": net_pnl,
        "ex_top3_usdt": ex_top3,
        "ex_top3_ratio_pct": ex_top3_ratio,
        "top3_share_pct": top3_share,
        "plateau_key": pk,
        "plateau_anchor_sharpe": _finite_float(pdoc.get("anchor_sharpe"), digits=3),
        "plateau_n_neighbors": _finite_int(pdoc.get("n_neighbors")),
        "plateau_mean_retention_pct": _finite_float(pdoc.get("mean_retention_pct"), digits=2),
        "plateau_min_retention_pct": _finite_float(pdoc.get("min_retention_pct"), digits=2),
        "plateau_h2_min_max": [_finite_float(x, digits=2) for x in h2_mm] if isinstance(h2_mm, list) else None,
        "plateau_q1_min_max": [_finite_float(x, digits=2) for x in q1_mm] if isinstance(q1_mm, list) else None,
    }

    corr_keys = set(pairwise_corr.keys()) | set(tail_corr.keys()) | set(worst_5pct_means.keys())
    ck = _match_corr_key(candidate_id, corr_keys)
    overall_c = (
        _finite_float(pairwise_corr.get(b1_anchor, {}).get(ck), digits=4)
        if (b1_anchor and ck)
        else None
    )
    tail_c = (
        _finite_float(tail_corr.get(b1_anchor, {}).get(ck), digits=4)
        if (b1_anchor and ck)
        else None
    )
    worst_mean = _finite_float(worst_5pct_means.get(ck), digits=3) if ck else None
    b1_correlation = {
        "anchor_id": b1_anchor,
        "corr_key": ck,
        "overall_corr": overall_c,
        "left_tail_corr": tail_c,
        "mean_return_on_b1_worst_5pct_pct": worst_mean,
    }

    symbols = anchor_row.get("symbols")
    sym_list = sorted(str(s) for s in symbols) if isinstance(symbols, list) else []

    # Exactly 11 structured profile fields per candidate.
    return {
        "candidate_id": candidate_id,
        "bucket": str(anchor_row.get("bucket", "UNKNOWN")),
        "role": str(anchor_row.get("role", "UNKNOWN")),
        "strategy": strategy,
        "symbols": sym_list,
        "primary_metrics_10bp": primary,
        "cost_stress": cost_stress,
        "subperiod_heatmap": subperiod_heatmap,
        "capacity_profile": {
            "tiers": cap_entries,
            "skip_rate_threshold_pct": SKIP_RATE_THRESHOLD_PCT,
            "min_viable_capital_usdt": min_viable,
        },
        "concentration_and_plateau": concentration_and_plateau,
        "b1_correlation": b1_correlation,
    }


def build_strategy_profiles(
    results_data: dict[str, Any],
    *,
    corr_data: dict[str, Any] | None = None,
    ledger_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic STRATEGY_PROFILE_V1 document from loaded R2-style evidence."""
    stage3 = results_data.get("stage3_pk_exact_5m", [])
    if not isinstance(stage3, list):
        stage3 = []
    stage2a = results_data.get("stage2a_exact_5m", [])
    stage2b = results_data.get("stage2b_plateau_and_clean", [])
    stage1 = results_data.get("stage1_fast_1h", [])
    plateau_summary = (
        results_data.get("plateau_summary", {})
        if isinstance(results_data.get("plateau_summary"), dict)
        else {}
    )

    corr_doc = corr_data if isinstance(corr_data, dict) else {}
    pairwise_corr = (
        corr_doc.get("pairwise_daily_correlation", {})
        if isinstance(corr_doc.get("pairwise_daily_correlation"), dict)
        else {}
    )
    tail_corr = (
        corr_doc.get("worst_5pct_left_tail_correlation", {})
        if isinstance(corr_doc.get("worst_5pct_left_tail_correlation"), dict)
        else {}
    )
    worst_5pct_means = (
        corr_doc.get("mean_return_on_b1_worst_5pct_days_pct", {})
        if isinstance(corr_doc.get("mean_return_on_b1_worst_5pct_days_pct"), dict)
        else {}
    )
    b1_anchor = _find_b1_anchor(sorted(set(pairwise_corr.keys()) | set(tail_corr.keys())))

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in stage3:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id") or row.get("run_id")
        if not isinstance(cid, str) or not cid:
            continue
        grouped.setdefault(cid, []).append(row)

    profiles = [
        _build_profile(
            cid,
            grouped[cid],
            plateau_summary=plateau_summary,
            pairwise_corr=pairwise_corr,
            tail_corr=tail_corr,
            worst_5pct_means=worst_5pct_means,
            b1_anchor=b1_anchor,
        )
        for cid in sorted(grouped.keys())
    ]
    profiles.sort(key=lambda p: (p["bucket"], p["candidate_id"]))

    subperiod_table = [
        {
            "candidate_id": p["candidate_id"],
            "bucket": p["bucket"],
            **p["subperiod_heatmap"],
        }
        for p in profiles
    ]
    capacity_matrix = [
        {
            "candidate_id": p["candidate_id"],
            "bucket": p["bucket"],
            "min_viable_capital_usdt": p["capacity_profile"]["min_viable_capital_usdt"],
            "tiers": p["capacity_profile"]["tiers"],
        }
        for p in profiles
    ]
    correlation_vs_b1 = [
        {
            "candidate_id": p["candidate_id"],
            "bucket": p["bucket"],
            **p["b1_correlation"],
        }
        for p in profiles
    ]

    doc = {
        "schema_version": SCHEMA_VERSION,
        "package_id": results_data.get("package_id"),
        "source_metadata": {
            "git_head": results_data.get("git_head"),
            "parent_sha": results_data.get("parent_sha"),
            "results_count_stage1": len(stage1) if isinstance(stage1, list) else 0,
            "results_count_stage2a": len(stage2a) if isinstance(stage2a, list) else 0,
            "results_count_stage2b": len(stage2b) if isinstance(stage2b, list) else 0,
            "results_count_stage3": len(stage3),
            "ledger": ledger_summary
            if ledger_summary is not None
            else {"present": False, "row_count": None, "unique_run_ids": None, "stage_counts": {}},
        },
        "subperiods": list(SUBPERIOD_ORDER),
        "capacity_tiers": [int(c) for c in CAPACITY_TIERS],
        "skip_rate_threshold_pct": SKIP_RATE_THRESHOLD_PCT,
        "b1_anchor": {
            "anchor_id": b1_anchor,
            "worst_5pct_threshold_pct": _finite_float(
                corr_doc.get("b1_worst_5pct_day_threshold_pct"), digits=3
            ),
            "worst_5pct_day_count": _finite_int(corr_doc.get("b1_worst_5pct_day_count")),
        },
        "meff_summary": corr_doc.get("r2_meff") if isinstance(corr_doc.get("r2_meff"), dict) else None,
        "profiles": profiles,
        "summary_tables": {
            "subperiod_heatmap": subperiod_table,
            "capacity_matrix": capacity_matrix,
            "correlation_vs_b1": correlation_vs_b1,
        },
    }
    return _sanitize_json(doc)


def _fmt(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, bool):
        return "YES" if val else "NO"
    if isinstance(val, int):
        return f"{val}{suffix}"
    if isinstance(val, float):
        if not math.isfinite(val):
            return "n/a"
        return f"{val:.{digits}f}{suffix}"
    return str(val)


def _fmt_cap(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"${int(val):,}" if float(val).is_integer() else f"${val:,.2f}"


def render_strategy_profiles_md(doc: dict[str, Any]) -> str:
    """Render deterministic Markdown report for a STRATEGY_PROFILE_V1 document."""
    meta = doc.get("source_metadata", {})
    ledger = meta.get("ledger", {})
    b1 = doc.get("b1_anchor", {})
    profiles = doc.get("profiles", [])

    lines: list[str] = [
        "# Strategy Profiles & Multi-Tier Capacity Report",
        "",
        f"- **Schema:** `{doc.get('schema_version')}`",
        f"- **Package:** `{doc.get('package_id') or 'n/a'}`",
        f"- **Git HEAD:** `{meta.get('git_head') or 'n/a'}`",
        f"- **Profiles:** `{len(profiles)}`",
        f"- **Ledger rows:** `{ledger.get('row_count') if ledger.get('present') else 'n/a'}`",
        (
            f"- **B1 anchor:** `{b1.get('anchor_id') or 'n/a'}` "
            f"(worst-5% threshold: `{_fmt(b1.get('worst_5pct_threshold_pct'), '%', 3)}`, "
            f"days: `{_fmt(b1.get('worst_5pct_day_count'))}`)"
        ),
        "",
        "## 1. Candidate Overview (10bp @ $5,000 Anchor)",
        "",
        "| Candidate | Bucket | Role | Net% | Sharpe | PeakDD% | BE bps | Ex-Top3 | Plateau Ret% | Min Viable | B1 Corr | Tail Corr |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for p in profiles:
        pm = p["primary_metrics_10bp"]
        cp = p["concentration_and_plateau"]
        bc = p["b1_correlation"]
        lines.append(
            f"| `{p['candidate_id']}` | {p['bucket']} | {p['role']} "
            f"| {_fmt(pm['net_pct'], '%')} | {_fmt(pm['sharpe'], '', 3)} "
            f"| {_fmt(pm['peak_dd_pct'], '%')} | {_fmt(pm['be_bps'])} "
            f"| {_fmt(cp['ex_top3_usdt'])} | {_fmt(cp['plateau_mean_retention_pct'], '%')} "
            f"| {_fmt_cap(p['capacity_profile']['min_viable_capital_usdt'])} "
            f"| {_fmt(bc['overall_corr'], '', 4)} | {_fmt(bc['left_tail_corr'], '', 4)} |"
        )

    lines.extend(
        [
            "",
            "## 2. Six-Subperiod Heatmap (10bp Net %)",
            "",
            "| Candidate | Bucket | " + " | ".join(SUBPERIOD_ORDER) + " |",
            "| :--- | :--- | " + " | ".join("---:" for _ in SUBPERIOD_ORDER) + " |",
        ]
    )
    for p in profiles:
        hm = p["subperiod_heatmap"]
        cells = " | ".join(_fmt(hm.get(sp), "%") for sp in SUBPERIOD_ORDER)
        lines.append(f"| `{p['candidate_id']}` | {p['bucket']} | {cells} |")

    lines.extend(
        [
            "",
            "## 3. Multi-Tier Capacity Degradation & BTC/Alt Skip Attribution (10bp)",
            "",
            f"Viability threshold: `valid=True` and `skip_rate_pct <= {doc.get('skip_rate_threshold_pct', SKIP_RATE_THRESHOLD_PCT):.1f}%`.",
            "",
            "| Candidate | Bucket | Tier | Valid | Net% | dNet vs 5k | Sharpe | Skip% | BTC Skip% | Alt Skip% | Min Viable |",
            "| :--- | :--- | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for p in profiles:
        mv = _fmt_cap(p["capacity_profile"]["min_viable_capital_usdt"])
        for cap in CAPACITY_TIERS:
            tkey = _tier_key(cap)
            entry = p["capacity_profile"]["tiers"].get(tkey)
            if entry is None:
                lines.append(
                    f"| `{p['candidate_id']}` | {p['bucket']} | {_fmt_cap(cap)} | n/a | n/a | n/a | n/a | n/a | n/a | n/a | {mv} |"
                )
                continue
            sk = entry["skip_info"]
            lines.append(
                f"| `{p['candidate_id']}` | {p['bucket']} | {_fmt_cap(cap)} "
                f"| {_fmt(entry['valid'])} | {_fmt(entry['net_pct'], '%')} "
                f"| {_fmt(entry['net_delta_vs_5000_pct'], '%')} | {_fmt(entry['sharpe'], '', 3)} "
                f"| {_fmt(sk['skip_rate_pct'], '%')} | {_fmt(sk['btc_skip_rate_pct'], '%')} "
                f"| {_fmt(sk['nonbtc_skip_rate_pct'], '%')} | {mv} |"
            )

    lines.extend(
        [
            "",
            "## 4. Concentration (`ex_top3_usdt`) & Plateau Retention",
            "",
            "| Candidate | Net PnL | Ex-Top3 | Ex-Top3% | Top3 Share% | Plateau Key | Neighbors | Mean Ret% | Min Ret% |",
            "| :--- | ---: | ---: | ---: | ---: | :--- | ---: | ---: | ---: |",
        ]
    )
    for p in profiles:
        cp = p["concentration_and_plateau"]
        lines.append(
            f"| `{p['candidate_id']}` | {_fmt(cp['net_pnl_usdt'])} | {_fmt(cp['ex_top3_usdt'])} "
            f"| {_fmt(cp['ex_top3_ratio_pct'], '%')} | {_fmt(cp['top3_share_pct'], '%')} "
            f"| {cp['plateau_key'] or 'n/a'} | {_fmt(cp['plateau_n_neighbors'])} "
            f"| {_fmt(cp['plateau_mean_retention_pct'], '%')} | {_fmt(cp['plateau_min_retention_pct'], '%')} |"
        )

    lines.extend(
        [
            "",
            "## 5. Overall vs B1 Worst-5% Left-Tail Correlation",
            "",
            "| Candidate | Bucket | Corr Key | Overall Corr | Left-Tail Corr | Mean Ret on B1 Worst 5% |",
            "| :--- | :--- | :--- | ---: | ---: | ---: |",
        ]
    )
    for p in profiles:
        bc = p["b1_correlation"]
        lines.append(
            f"| `{p['candidate_id']}` | {p['bucket']} | {bc['corr_key'] or 'n/a'} "
            f"| {_fmt(bc['overall_corr'], '', 4)} | {_fmt(bc['left_tail_corr'], '', 4)} "
            f"| {_fmt(bc['mean_return_on_b1_worst_5pct_pct'], '%', 3)} |"
        )
    lines.append("")
    return "\n".join(lines)


def profile_evidence(
    results: str | Path,
    output_dir: str | Path,
    *,
    corr: str | Path | None = None,
    ledger: str | Path | None = None,
) -> dict[str, Any]:
    """Read evidence files (read-only) and write deterministic JSON + Markdown reports."""
    results_path = Path(results)
    corr_path = Path(corr) if corr else None
    ledger_path = Path(ledger) if ledger else None
    out_dir = Path(output_dir)

    with results_path.open("r", encoding="utf-8") as fh:
        results_data = json.load(fh)
    corr_data = None
    if corr_path is not None:
        with corr_path.open("r", encoding="utf-8") as fh:
            corr_data = json.load(fh)
    ledger_summary = _count_ledger_rows(ledger_path)

    doc = build_strategy_profiles(
        results_data,
        corr_data=corr_data,
        ledger_summary=ledger_summary,
    )
    md_text = render_strategy_profiles_md(doc)

    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "strategy_profiles.json"
    md_path = out_dir / "STRATEGY_PROFILES.md"
    json_path.write_text(
        json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(md_text, encoding="utf-8")

    return {
        "schema_version": SCHEMA_VERSION,
        "n_profiles": len(doc["profiles"]),
        "output_dir": str(out_dir),
        "json_path": str(json_path),
        "md_path": str(md_path),
    }


__all__ = [
    "CAPACITY_TIERS",
    "SCHEMA_VERSION",
    "SKIP_RATE_THRESHOLD_PCT",
    "SUBPERIOD_ORDER",
    "build_strategy_profiles",
    "profile_evidence",
    "render_strategy_profiles_md",
]
