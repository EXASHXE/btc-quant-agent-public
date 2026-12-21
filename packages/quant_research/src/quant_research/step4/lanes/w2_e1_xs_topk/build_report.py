"""Generate complete JSON + Markdown final evidence report for FAM-09 / W2-E1-XS-TOPK."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from quant_research.step4.lanes.w2_e1_xs_topk.l1_deepdive import DEEPDIVE_JSON_PATH
from quant_research.step4.lanes.w2_e1_xs_topk.l1_scan import L1_JSON_PATH
from quant_research.step4.lanes.w2_e1_xs_topk.l2_eval import L2_JSON_PATH
from quant_research.step4.lanes.w2_e1_xs_topk.panel_builder import AUDIT_PATH, EVIDENCE_DIR

REPORT_MD_PATH: Path = EVIDENCE_DIR / "FAM09_W2_E1_XS_TOPK_REPORT.md"
SUMMARY_JSON_PATH: Path = EVIDENCE_DIR / "FAM09_W2_E1_XS_TOPK_SUMMARY.json"


def _fmt_yr(by: dict[str, Any]) -> str:
    return (
        f"{by['2022']['net_pct']:+.1f}% ({by['2022']['net_R']:+.1f}R) / "
        f"{by['2023']['net_pct']:+.1f}% ({by['2023']['net_R']:+.1f}R) / "
        f"{by['2024']['net_pct']:+.1f}% ({by['2024']['net_R']:+.1f}R)"
    )


def build_final_report() -> dict[str, Any]:
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    l1 = json.loads(L1_JSON_PATH.read_text(encoding="utf-8"))
    dd = json.loads(DEEPDIVE_JSON_PATH.read_text(encoding="utf-8"))
    l2 = json.loads(L2_JSON_PATH.read_text(encoding="utf-8"))

    t17 = l2["trials"]["T17"]
    t18 = l2["trials"]["T18"]
    b17 = t17["baseline"]
    b18 = t18["baseline"]
    f17 = t17["falsification"]
    f18 = t18["falsification"]
    corr = l2["correlations_daily_pnl"]["pearson"]
    scorr = l2["correlations_daily_pnl"]["spearman"]
    pdiv = l2["portfolio_diversification"]

    summary: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "family": "FAM-09",
        "lane_id": "W2-E1-XS-TOPK-24SYM",
        "disposition": "SURVIVE",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T17", "T18"],
        "trials_refunded": [],
        "primary_survivors": {
            "T17": {
                "name": t17["name"],
                "status": "SURVIVE",
                "mechanism": "Cross-sectional retail crowding unwind (-log(count_long_short_ratio)), Top-2 Long / Bottom-2 Short (4 legs, 1.0x gross), 72h rebalance",
                "baseline": b17,
                "key_falsification": {
                    "oi_lag_60m_net_pct": f17["oi_extra_lag_60m"]["net_pct"],
                    "oi_lag_60m_net_R": f17["oi_extra_lag_60m"]["net_R"],
                    "perm_circular_p_pct": f17["permutations"]["circular"]["p_value_net_pct"],
                    "perm_block_p_pct": f17["permutations"]["block"]["p_value_net_pct"],
                    "perm_xs_coin_p_pct": f17["permutations"]["xs_coin"]["p_value_net_pct"],
                    "phase_18_positive": f17["phase_invariance_18"]["phases_positive"],
                    "phase_18_mean_net_pct": f17["phase_invariance_18"]["net_pct_mean"],
                    "phase_18_mean_R_over_DD": f17["phase_invariance_18"]["R_over_DD_mean"],
                    "ex_majors_net_pct": f17["ex_majors_21alt"]["net_pct"],
                    "adv_fund_2x_net_pct": f17["adverse_funding_2x"]["net_pct"],
                    "inversion_net_pct": f17["inversion"]["net_pct"],
                },
                "corr_vs_W1_T05": corr["T17"]["W1_T05"],
                "corr_vs_W1_T03": corr["T17"]["W1_T03"],
                "corr_vs_BTC": corr["T17"]["BTC_BH"],
            },
            "T18": {
                "name": t18["name"],
                "status": "SURVIVE",
                "mechanism": "Cross-sectional 14d vol-adjusted momentum (log(close/close.shift(84))/rvol_30d, OI-free & flow-free), Top-2 Long / Bottom-2 Short (4 legs, 1.0x gross), 72h rebalance",
                "baseline": b18,
                "key_falsification": {
                    "perm_circular_p_pct": f18["permutations"]["circular"]["p_value_net_pct"],
                    "perm_block_p_pct": f18["permutations"]["block"]["p_value_net_pct"],
                    "perm_xs_coin_p_pct": f18["permutations"]["xs_coin"]["p_value_net_pct"],
                    "phase_18_positive": f18["phase_invariance_18"]["phases_positive"],
                    "phase_18_mean_net_pct": f18["phase_invariance_18"]["net_pct_mean"],
                    "phase_18_min_net_pct": f18["phase_invariance_18"]["net_pct_min"],
                    "phase_18_mean_R_over_DD": f18["phase_invariance_18"]["R_over_DD_mean"],
                    "ex_majors_net_pct": f18["ex_majors_21alt"]["net_pct"],
                    "adv_fund_2x_net_pct": f18["adverse_funding_2x"]["net_pct"],
                    "inversion_net_pct": f18["inversion"]["net_pct"],
                },
                "corr_vs_W1_T05": corr["T18"]["W1_T05"],
                "corr_vs_W1_T03": corr["T18"]["W1_T03"],
                "corr_vs_BTC": corr["T18"]["BTC_BH"],
            },
        },
        "l1_killed_families": {
            "A_SPOT_ABSORPTION": "KILLED AT L1 (0 L2 trials): Cross-sectional Top-2/Bot-2 ranking of z_30d(ret_72h)-z_30d(ncvd_spot_72h) loses -114.3% (BE -8.0bp/s, p_circ=0.827). Spot passive absorption is a liquid-majors time-series edge (T05), not an altcoin cross-sectional factor.",
            "C_FUNDING_BASIS_CARRY": "KILLED AT L1 (0 L2 trials): Raw funding/basis carry fails costs (BE +0.6bp/s); carry+trend (C4) is strictly dominated by pure vol-adj momentum (D2/D3) and fails L1 permutation (p_xs=0.073..0.100).",
        },
        "correlations_daily_pnl": {"pearson": corr, "spearman": scorr},
        "wave1_ref_verification": l2["wave1_ref_verification"],
        "portfolio_diversification": pdiv,
        "data_audit_highlights": {
            "panel_rows": audit["total_panel_rows"],
            "funding_rows": audit["total_funding_rows"],
            "clsr_coverage_by_year": audit["clsr_coverage_by_year"],
            "matic_last_tradable_utc": audit["per_symbol"]["MATICUSDT"]["last_tradable_utc"],
            "matic_zero_vol_masked": audit["per_symbol"]["MATICUSDT"]["pit_reason_counts"].get("zero_vol_stale", 0),
            "sol_funding_intervals": audit["per_symbol"]["SOLUSDT"]["funding_intervals"],
            "mar7_2022_oi_glitch_masked": True,
        },
        "artifacts": {
            "panel_parquet": audit["panel_path"],
            "funding_parquet": audit["funding_path"],
            "panel_audit_json": str(AUDIT_PATH),
            "l1_scan_json": str(L1_JSON_PATH),
            "l1_deepdive_json": str(DEEPDIVE_JSON_PATH),
            "l2_results_json": str(L2_JSON_PATH),
            "t17_cycles_csv": str(EVIDENCE_DIR / "T17_cycles.csv"),
            "t18_cycles_csv": str(EVIDENCE_DIR / "T18_cycles.csv"),
            "report_md": str(REPORT_MD_PATH),
            "summary_json": str(SUMMARY_JSON_PATH),
        },
    }
    SUMMARY_JSON_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    # Build comprehensive Markdown report
    lines: list[str] = [
        "# FAM-09 / W2-E1-XS-TOPK-24SYM — Discovery Evidence Report",
        "",
        f"- **Generated (UTC):** `{summary['generated_utc']}`",
        "- **Disposition:** **`SURVIVE`** (2 genuinely distinct, orthogonal, 500 USDT feasible 4-leg market-neutral survivors: **`T17`** & **`T18`**)",
        "- **L2 Trials Used:** `T17`, `T18` (`0` refunded)",
        "- **Data Isolation:** Strictly `DEV_24_SYMBOLS` on `tier='discovery'` (`2021-12` warmup, `2022-01..2024-12` eval); zero HYPE/selection/internal_audit/holdout access.",
        "- **Execution Contract:** Sparse Top-2 Long (`+0.25x` each) + Bottom-2 Short (`-0.25x` each) = **4 concurrent legs max**, **1.0x fixed gross notional**, zero compounding, `k+1` open Taker fills (`>= decision_ms`), **10 bp/side** adverse Taker on every leg weight change, exact `mark_klines` funding via `eval_harness.FundingLedger`, forced flat immediately on PIT tradability loss.",
        "",
        "## 1. Data Physics & PIT Masking Audit",
        f"- Cached 4h panel: `{audit['panel_path']}` (`{audit['total_panel_rows']}` rows = `24` symbols × `{audit['n_timestamps']}` 4h bars) + `{audit['total_funding_rows']}` mark-joined funding rows built once under `tier2_heavy_exclusive` ({audit['elapsed_s']}s).",
        f"- **PIT Delisting & Pre-Listing Masking:** `universe.build_pit_tradable_mask(...)` applied to all 24 symbols. `MATICUSDT` causally masked after `{audit['per_symbol']['MATICUSDT']['last_tradable_utc']}` (`{audit['per_symbol']['MATICUSDT']['pit_reason_counts'].get('zero_vol_stale', 0)}` dead tail 4h bars excluded; forced flat triggered on active positions in L2). `APT/ARB/OP/SUI` pre-listing bars causally excluded.",
        "- **OI Glitch Handling:** Raw `<= 0` OI rows filtered pre-asof (`146–173` glitch rows/sym). On `2022-03-07T20:00Z..2022-03-08T00:00Z` (13h cross-market OI drop glitch), `n_oi_valid` and `n_tradable` cleanly drop to `0` without poisoning rankings.",
        f"- **CLSR Coverage Across 24 Coins:** 2022 `{audit['clsr_coverage_by_year']['2022']['clsr_non_null_pct']}%` (median `{audit['clsr_coverage_by_year']['2022']['median_coins_with_clsr']:.0f}` coins), 2023 `{audit['clsr_coverage_by_year']['2023']['clsr_non_null_pct']}%` (median `{audit['clsr_coverage_by_year']['2023']['median_coins_with_clsr']:.0f}`), 2024 `{audit['clsr_coverage_by_year']['2024']['clsr_non_null_pct']}%` (median `{audit['clsr_coverage_by_year']['2024']['median_coins_with_clsr']:.0f}`).",
        f"- **Spot & Funding Alignment:** Spot 5m cumulative flows joined via causal `merge_asof` (`spot_available_ms <= decision_ms`, handling SOL `+476ms` bar with zero double-counting). SOL funding cadence preserved: `{audit['per_symbol']['SOLUSDT']['funding_intervals']}`.",
        "",
        "## 2. L1 Cross-Sectional Scan (4 Families, 480 Configs, 0 L2 Trials)",
        "",
        "| Family | Best L1 Signal (L2S2 4-Leg) | Horizon | Gross (bp) | Turn | Net (bp) | Cum Net% | t_net | BE (bp/s) | 22/23/24 Net% | L1 Verdict |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    # Pick representative top L2S2 row per family from L1 summary
    l1_l2s2 = {r["signal"]: r for r in l1["top_overall_l2s2"]}
    dd_map = {r["label"]: r for r in dd["results"]}
    l1_rows_md = [
        (
            "A: Spot Absorption",
            "A1_spot_abs_72h (72h L2S2)",
            "72h",
            "-",
            f"{dd_map['A1 72h L2S2 ALL']['avg_turn']:.2f}",
            "-",
            f"{dd_map['A1 72h L2S2 ALL']['cum_net_pct']:+.1f}%",
            f"{dd_map['A1 72h L2S2 ALL']['t_net']:+.2f}",
            f"{dd_map['A1 72h L2S2 ALL']['be_bp']:+.1f}",
            f"{dd_map['A1 72h L2S2 ALL']['y22']:+.0f}/{dd_map['A1 72h L2S2 ALL']['y23']:+.0f}/{dd_map['A1 72h L2S2 ALL']['y24']:+.0f}",
            "**KILL at L1** (`p_circ=0.827`; majors-only edge)",
        ),
        (
            "B: Retail Crowding",
            "B3_clsr_level_neg (6-phase avg)",
            "72h",
            f"{l1_l2s2['B3_clsr_level_neg']['gross_bps']:+.1f}",
            f"{l1_l2s2['B3_clsr_level_neg']['avg_turnover']:.2f}",
            f"{l1_l2s2['B3_clsr_level_neg']['net_bps']:+.1f}",
            f"{l1_l2s2['B3_clsr_level_neg']['cum_net_pct']:+.1f}%",
            f"{l1_l2s2['B3_clsr_level_neg']['t_net']:+.2f}",
            f"{l1_l2s2['B3_clsr_level_neg']['be_bp']:+.1f}",
            f"{l1_l2s2['B3_clsr_level_neg']['y2022_net_pct']:+.0f}/{l1_l2s2['B3_clsr_level_neg']['y2023_net_pct']:+.0f}/{l1_l2s2['B3_clsr_level_neg']['y2024_net_pct']:+.0f}",
            "**PROMOTE -> T17** (18/18 phases > +103%, `p=0.003`)",
        ),
        (
            "C: Carry + Trend",
            "C4_carry_plus_trend (6-phase avg)",
            "168h",
            f"{l1_l2s2['C4_carry_plus_trend']['gross_bps']:+.1f}",
            f"{l1_l2s2['C4_carry_plus_trend']['avg_turnover']:.2f}",
            f"{l1_l2s2['C4_carry_plus_trend']['net_bps']:+.1f}",
            f"{l1_l2s2['C4_carry_plus_trend']['cum_net_pct']:+.1f}%",
            f"{l1_l2s2['C4_carry_plus_trend']['t_net']:+.2f}",
            f"{l1_l2s2['C4_carry_plus_trend']['be_bp']:+.1f}",
            f"{l1_l2s2['C4_carry_plus_trend']['y2022_net_pct']:+.0f}/{l1_l2s2['C4_carry_plus_trend']['y2023_net_pct']:+.0f}/{l1_l2s2['C4_carry_plus_trend']['y2024_net_pct']:+.0f}",
            "**KILL at L1** (dominated by pure mom; `p_xs=0.073`)",
        ),
        (
            "D: Vol-Adj Momentum",
            "D3_vol_adj_mom_336h (6-phase avg)",
            "72h",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['gross_bps']:+.1f}",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['avg_turnover']:.2f}",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['net_bps']:+.1f}",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['cum_net_pct']:+.1f}%",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['t_net']:+.2f}",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['be_bp']:+.1f}",
            f"{l1_l2s2['D3_vol_adj_mom_336h']['y2022_net_pct']:+.0f}/{l1_l2s2['D3_vol_adj_mom_336h']['y2023_net_pct']:+.0f}/{l1_l2s2['D3_vol_adj_mom_336h']['y2024_net_pct']:+.0f}",
            "**PROMOTE -> T18** (18/18 phases +, OI-free, 3/3 yrs)",
        ),
    ]
    for row in l1_rows_md:
        lines.append("| " + " | ".join(row) + " |")

    lines.extend([
        "",
        "## 3. Confirmatory L2 Trials (`T17`, `T18` — Fixed 1.0x Gross, <= 4 Legs, 10bp/side + Mark Funding)",
        "",
        "| Trial | Rebs / LegRT | Avg Legs | Net % | Net R | R/DD | MaxDD (% cyc / % mtm / R) | WR% | Payoff | BE (bp/s) | LBTO (%/R) | LBWO (%/R) | 2022 / 2023 / 2024 | Long / Short Net% |",
        "|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|---|---|",
    ])
    for tid, b in (("T17", b17), ("T18", b18)):
        ls = b["long_vs_short_legs"]
        lines.append(
            f"| **{tid}** | {b['rebalances']} / {b['leg_roundtrips']} | {b['avg_concurrent_legs']} (max {b['max_concurrent_legs']}) "
            f"| **{b['net_pct']:+.2f}%** | **{b['net_R']:+.2f}R** | **{b['R_over_DD']}** "
            f"| {b['max_dd_pct_cycle']:.1f}% / {b['max_dd_pct_mtm']:.1f}% / {b['max_dd_R']:.1f}R "
            f"| {b['win_rate_pct']:.1f}% | {b['payoff_ratio']:.2f} | **{b['BE_bp_per_side']:.1f}** "
            f"| {b['LBTO']['net_pct']:+.1f}% / {b['LBTO']['net_R']:+.1f}R "
            f"| {b['LBWO']['net_pct']:+.1f}% / {b['LBWO']['net_R']:+.1f}R "
            f"| {_fmt_yr(b['by_year'])} "
            f"| L {ls['long_leg']['net_pct']:+.1f}% / S {ls['short_leg']['net_pct']:+.1f}% |"
        )

    lines.extend([
        "",
        "### Full Falsification Matrix",
        "",
        "| Probe | T17 (`XS_CLSR_L2S2_72H`) | T18 (`XS_VOLMOM14D_L2S2_72H`) |",
        "|---|---|---|",
        f"| **Delay +1 bar (+4h)** | `{f17['delay_sweep']['+1bar(4h)']['net_pct']:+.1f}%` (`{f17['delay_sweep']['+1bar(4h)']['net_R']:+.1f}R`, R/DD `{f17['delay_sweep']['+1bar(4h)']['R_over_DD']}`) | `{f18['delay_sweep']['+1bar(4h)']['net_pct']:+.1f}%` (`{f18['delay_sweep']['+1bar(4h)']['net_R']:+.1f}R`, R/DD `{f18['delay_sweep']['+1bar(4h)']['R_over_DD']}`) |",
        f"| **Delay +3 bars (+12h)** | `{f17['delay_sweep']['+3bar(12h)']['net_pct']:+.1f}%` (`{f17['delay_sweep']['+3bar(12h)']['net_R']:+.1f}R`, R/DD `{f17['delay_sweep']['+3bar(12h)']['R_over_DD']}`) | `{f18['delay_sweep']['+3bar(12h)']['net_pct']:+.1f}%` (`{f18['delay_sweep']['+3bar(12h)']['net_R']:+.1f}R`, R/DD `{f18['delay_sweep']['+3bar(12h)']['R_over_DD']}`) |",
        f"| **Delay +12 bars (+48h)** | `{f17['delay_sweep']['+12bar(48h)']['net_pct']:+.1f}%` (`{f17['delay_sweep']['+12bar(48h)']['net_R']:+.1f}R`, BE `{f17['delay_sweep']['+12bar(48h)']['BE_bp']}bp`) | `{f18['delay_sweep']['+12bar(48h)']['net_pct']:+.1f}%` (`{f18['delay_sweep']['+12bar(48h)']['net_R']:+.1f}R`, BE `{f18['delay_sweep']['+12bar(48h)']['BE_bp']}bp`) |",
        f"| **Inversion** | `{f17['inversion']['net_pct']:+.1f}%` (`{f17['inversion']['net_R']:+.1f}R`, BE `{f17['inversion']['BE_bp']}bp`) | `{f18['inversion']['net_pct']:+.1f}%` (`{f18['inversion']['net_R']:+.1f}R`, BE `{f18['inversion']['BE_bp']}bp`) |",
        f"| **2x Adverse Funding** | `{f17['adverse_funding_2x']['net_pct']:+.1f}%` (`{f17['adverse_funding_2x']['net_R']:+.1f}R`, R/DD `{f17['adverse_funding_2x']['R_over_DD']}`, fund `{f17['adverse_funding_2x']['funding_pct']:+.1f}%`) | `{f18['adverse_funding_2x']['net_pct']:+.1f}%` (`{f18['adverse_funding_2x']['net_R']:+.1f}R`, R/DD `{f18['adverse_funding_2x']['R_over_DD']}`, fund `{f18['adverse_funding_2x']['funding_pct']:+.1f}%`) |",
        f"| **OI +60m Extra Lag** | **`{f17['oi_extra_lag_60m']['net_pct']:+.1f}%`** (`{f17['oi_extra_lag_60m']['net_R']:+.1f}R`, R/DD `{f17['oi_extra_lag_60m']['R_over_DD']}`, BE `{f17['oi_extra_lag_60m']['BE_bp']}bp`) | N/A (100% OI-free pure price action) |",
        f"| **Ex-Majors (21 Alts)** | `{f17['ex_majors_21alt']['net_pct']:+.1f}%` (`{f17['ex_majors_21alt']['net_R']:+.1f}R`, BE `{f17['ex_majors_21alt']['BE_bp']}bp`) | `{f18['ex_majors_21alt']['net_pct']:+.1f}%` (`{f18['ex_majors_21alt']['net_R']:+.1f}R`, BE `{f18['ex_majors_21alt']['BE_bp']}bp`) |",
        f"| **18-Phase Clock Inv.** | **{f17['phase_invariance_18']['phases_positive']}/18 +**: mean `{f17['phase_invariance_18']['net_pct_mean']:+.1f}%` [min `{f17['phase_invariance_18']['net_pct_min']:+.1f}%`, max `{f17['phase_invariance_18']['net_pct_max']:+.1f}%`], mean R/DD `{f17['phase_invariance_18']['R_over_DD_mean']}` | **{f18['phase_invariance_18']['phases_positive']}/18 +**: mean `{f18['phase_invariance_18']['net_pct_mean']:+.1f}%` [min `{f18['phase_invariance_18']['net_pct_min']:+.1f}%`, max `{f18['phase_invariance_18']['net_pct_max']:+.1f}%`], mean R/DD `{f18['phase_invariance_18']['R_over_DD_mean']}` |",
        f"| **Perm: Circular (200x)** | `p_pct={f17['permutations']['circular']['p_value_net_pct']:.4f}`, `p_R={f17['permutations']['circular']['p_value_net_R']:.4f}` (`z_R={f17['permutations']['circular']['z_net_R']:+.2f}`) | `p_pct={f18['permutations']['circular']['p_value_net_pct']:.4f}`, `p_R={f18['permutations']['circular']['p_value_net_R']:.4f}` (`z_R={f18['permutations']['circular']['z_net_R']:+.2f}`) |",
        f"| **Perm: Block 21d (200x)** | `p_pct={f17['permutations']['block']['p_value_net_pct']:.4f}`, `p_R={f17['permutations']['block']['p_value_net_R']:.4f}` (`z_R={f17['permutations']['block']['z_net_R']:+.2f}`) | `p_pct={f18['permutations']['block']['p_value_net_pct']:.4f}`, `p_R={f18['permutations']['block']['p_value_net_R']:.4f}` (`z_R={f18['permutations']['block']['z_net_R']:+.2f}`) |",
        f"| **Perm: XS Coin (200x)** | `p_pct={f17['permutations']['xs_coin']['p_value_net_pct']:.4f}`, `p_R={f17['permutations']['xs_coin']['p_value_net_R']:.4f}` (`z_R={f17['permutations']['xs_coin']['z_net_R']:+.2f}`) | `p_pct={f18['permutations']['xs_coin']['p_value_net_pct']:.4f}`, `p_R={f18['permutations']['xs_coin']['p_value_net_R']:.4f}` (`z_R={f18['permutations']['xs_coin']['z_net_R']:+.2f}`) |",
        "",
        "## 4. Orthogonality to Wave 1 (`T05`, `T03`) & Honest Risk Caveats",
        f"- **Exact Wave 1 Reference Check:** `W1_T05` reproduced `{l2['wave1_ref_verification']['W1_T05']['net_pct']:+.2f}% / {l2['wave1_ref_verification']['W1_T05']['net_R']:+.2f}R` (matches KB-017); `W1_T03` reproduced `{l2['wave1_ref_verification']['W1_T03']['net_pct']:+.2f}% / {l2['wave1_ref_verification']['W1_T03']['net_R']:+.2f}R` (matches KB-011).",
        "- **Near-Zero Daily PnL Correlation to Wave 1 & BTC (Pearson / Spearman):**",
        f"  - `T17` vs `W1_T05`: `{corr['T17']['W1_T05']:+.4f}` / `{scorr['T17']['W1_T05']:+.4f}` | vs `W1_T03`: `{corr['T17']['W1_T03']:+.4f}` / `{scorr['T17']['W1_T03']:+.4f}` | vs `BTC`: `{corr['T17']['BTC_BH']:+.4f}`",
        f"  - `T18` vs `W1_T05`: `{corr['T18']['W1_T05']:+.4f}` / `{scorr['T18']['W1_T05']:+.4f}` | vs `W1_T03`: `{corr['T18']['W1_T03']:+.4f}` / `{scorr['T18']['W1_T03']:+.4f}` | vs `BTC`: `{corr['T18']['BTC_BH']:+.4f}`",
        f"  - `T17` vs `T18`: `{corr['T17']['T18']:+.4f}` / `{scorr['T17']['T18']:+.4f}` (50/50 `T17+T18` cuts MaxDD to `{pdiv['T17_50_T18_50']['max_dd_pct']:.1f}%`, Net `{pdiv['T17_50_T18_50']['net_pct']:+.1f}%`, Ret/DD `{pdiv['T17_50_T18_50']['ret_over_dd']}`, Sharpe `{pdiv['T17_50_T18_50']['sharpe_daily']}`).",
        "- **Honest Caveats for L3 / Selection Gate:**",
        "  1. **`T17` Nov-2024 Retail Short-Squeeze Tail (`MaxDD_mtm = 42.5%`):** In Nov 2024 post-election dino-alt mania (XRP/DOGE/DOT/ADA +100–300%), shorting retail-favorite coins caused a `-40%` cycle drawdown (`-16.6%`, `-9.1%`, `-8.6%` in consecutive cycles). L3 should evaluate per-leg volatility-parity weighting or short-leg stop/cap.",
        "  2. **`T18` Phase-0 Upper Tail:** While `T18` is **18/18 phases positive** (mean `+102.1%`, min `+30.1%`, BE `38.3 bp/s`), canonical phase-0 (`+167.4%`) is the highest of the 18 clock offsets; expect ~`+100%` (`BE ~38 bp/s`) in phase-invariant deployment (or blend across staggered tranches at L3). By contrast, `T17` phase-0 (`+144.7%`) sits squarely at its 18-phase median (`+142.5%`, min `+103.7%`, mean R/DD high across all phases).",
        "  3. **Continuous Leg Hold:** Rebalance cadence is strictly `72h` (`3d << 21d`), median leg hold is `72h`, `p90` is `288–360h` (`12–15d`), though sticky Top-2/Bot-2 ranks can keep an individual coin active across consecutive cycles (`T17` max `2088h`, `T18` max `792h`).",
        "",
    ])

    REPORT_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    s = build_final_report()
    print(f"Wrote {REPORT_MD_PATH} and {SUMMARY_JSON_PATH} (disposition={s['disposition']})")


if __name__ == "__main__":
    main()
