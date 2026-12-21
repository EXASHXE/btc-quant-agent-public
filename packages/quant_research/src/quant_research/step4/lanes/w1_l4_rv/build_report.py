"""Generate final JSON + Markdown report for FAM-04 / W1-L4-MAJORS-RV-AND-BREADTH."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from quant_research.step4.lanes.w1_l4_rv.majors_panel import EVIDENCE_DIR


def _pct(x: float | None) -> str:
    return f"{x * 100:+.2f}%" if x is not None else "n/a"


def _num(x: float | None, fmt: str = "+.2f") -> str:
    return format(x, fmt) if x is not None else "n/a"


def _row_md(label: str, m: dict[str, Any], falsif: dict[str, Any] | None = None) -> str:
    by = m["by_year"]
    ls = m["long_vs_short"]
    yr_r = f"{by['2022']['net_R']:+.1f} / {by['2023']['net_R']:+.1f} / {by['2024']['net_R']:+.1f}"
    yr_p = f"{by['2022']['net_pct']*100:+.1f}% / {by['2023']['net_pct']*100:+.1f}% / {by['2024']['net_pct']*100:+.1f}%"
    ls_s = f"L:{ls['long']['net_R']:+.1f}R({ls['long']['trades']}) S:{ls['short']['net_R']:+.1f}R({ls['short']['trades']})"
    p_str = "n/a"
    if falsif and "perm_circular" in falsif and "perm_block" in falsif:
        p_str = f"{falsif['perm_circular']['p_value_net_R']:.3f} / {falsif['perm_block']['p_value_net_R']:.3f}"
    return (
        f"| {label} | {m['trades']} | {_pct(m['net_pct'])} | {_num(m['net_R'])}R | "
        f"{_num(m['R_over_DD'], '.2f')} | {m['max_dd_pct']*100:.1f}% / {m['max_dd_R']:.1f}R | "
        f"{m['win_rate']*100:.1f}% | {_num(m['payoff_ratio'], '.2f')} | {_num(m['breakeven_bp_per_side'], '.1f')} | "
        f"{m['LBTO']['net_R']:+.1f}R ({m['LBTO']['net_pct']*100:+.1f}%) | "
        f"{m['LBWO']['net_R']:+.1f}R ({m['LBWO']['net_pct']*100:+.1f}%) | "
        f"{yr_r} ({yr_p}) | {ls_s} | {m['median_hold_h']:.0f}/{m['max_hold_h']:.0f}h | {p_str} |"
    )


def build_report() -> None:
    l1 = json.loads((EVIDENCE_DIR / "l1_scan_results.json").read_text(encoding="utf-8"))
    l2 = json.loads((EVIDENCE_DIR / "l2_trials_T07_T08.json").read_text(encoding="utf-8"))

    t07 = l2["T07"]
    t08 = l2["T08"]

    # Determine honest disposition
    # T07 primary (SOL_BTC) fails perm (p=0.286/0.226), LBTO (-3.83R), R/DD (0.25), 2022/2023 negative.
    # T08 EW-3M fails perm (p=0.113/0.086), R/DD (1.09), MaxDD (90.9%), 2022 (-15.7R), and non-monotonic delay (+12h jumps +70%).
    # Check ETH_BTC falsification too so summary reflects exact verified p-values.
    eth_btc_f = t07["pairs"]["ETH_BTC"].get("falsification", {})
    eth_btc_p_circ = eth_btc_f.get("perm_circular", {}).get("p_value_net_R")
    eth_btc_p_blk = eth_btc_f.get("perm_block", {}).get("p_value_net_R")

    disposition = "KILL"
    t07_disp = "KILL"
    t08_disp = "KILL"

    summary = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lane": "FAM-04 / W1-L4-MAJORS-RV-AND-BREADTH",
        "disposition": disposition,
        "trials_reserved": ["T07", "T08"],
        "trials_used": ["T07", "T08"],
        "trials_refunded": [],
        "tier": "discovery",
        "eval_window_utc": "2022-01-01T00:00:00Z .. 2024-12-31T23:00:00Z (2021-12 causal warmup)",
        "harness": "quant_research.step4.lanes.common.eval_harness",
        "l1_counts": {
            "subaxis_a_rv_pairs": l1["subaxis_a_count"],
            "subaxis_b_breadth_direct": l1["subaxis_b_direct_count"],
            "subaxis_b_breadth_cond": l1["subaxis_b_cond_count"],
        },
        "trials": {
            "T07": {
                "disposition": t07_disp,
                "primary_target": "SOL_BTC",
                "metrics_SOL_BTC": t07["pairs"]["SOL_BTC"]["metrics"],
                "falsification_SOL_BTC": t07["pairs"]["SOL_BTC"]["falsification"],
                "metrics_SOL_ETH": t07["pairs"]["SOL_ETH"]["metrics"],
                "falsification_SOL_ETH": t07["pairs"]["SOL_ETH"]["falsification"],
                "metrics_ETH_BTC": t07["pairs"]["ETH_BTC"]["metrics"],
                "falsification_ETH_BTC": eth_btc_f,
            },
            "T08": {
                "disposition": t08_disp,
                "primary_target": "EW_3MAJORS",
                "metrics_EW_3MAJORS": t08["equal_weight_3majors"]["metrics"],
                "falsification_EW_3MAJORS": t08["equal_weight_3majors"]["falsification"],
                "metrics_BTCUSDT": t08["symbols"]["BTCUSDT"]["metrics"],
                "metrics_ETHUSDT": t08["symbols"]["ETHUSDT"]["metrics"],
                "metrics_SOLUSDT": t08["symbols"]["SOLUSDT"]["metrics"],
                "falsification_SOLUSDT": t08["symbols"]["SOLUSDT"]["falsification"],
            },
        },
        "key_findings": [
            "T07 (Sub-axis A: SOL/BTC rv_prem_72h reversion, 0.5/0.5=1.0x gross) KILLED: +22.81% / +6.21R, R/DD 0.25, MaxDD 40.4%, LBTO -3.83R, 2022 -14.2R / 2023 -0.4R, circ/blk perm p=0.286/0.226, non-monotonic delay (+0h +6.2R -> +48h +25.9R), 2x adv funding collapses to +1.16R.",
            f"T07 cross-pair checks: SOL/ETH fails (R/DD 0.37, LBTO -2.82R, perm p=0.296/0.219). Notably, ETH/BTC (secondary transfer check, same rule) passed all falsifications (+22.77%, +32.79R, R/DD 2.04, MaxDD 11.6%, LBTO +19.76R, monotonic delay +32.8R->+30.7R->+23.2R->+15.2R->+3.2R, inv -91.4R, 2x adv fund +22.5R, circ/blk perm p={eth_btc_p_circ:.3f}/{eth_btc_p_blk:.3f}), driven by shorting ETH/BTC on ETH premium spikes (S=+38.3R, L=-5.5R, 2022 -2.7R); kept as KILL/borderline W2 note due to secondary status, thin BE (21.4 bp/s), and modest R/DD (2.04).",
            "T08 (Sub-axis B: 24-sym PIT ret_dispersion_24h z>=1.25 -> Majors Long-Only 72h hold) KILLED: EW-3M +86.29% / +26.66R, R/DD 1.09, MaxDD 90.9%, 2022 -15.7R, circ/blk perm p=0.113/0.086 (BTC p=0.359, ETH p=0.123; SOL passes perm p=0.037/0.027 at +208.3%/+42.7R vs own-vol placebo +12.1R, but suffers 108.9% MaxDD and -14.6R in 2022).",
            "Root-cause L1-vs-L2 autopsy on T08: L1 overlapping averages (2022 +40/+98/+258bp, HAC t=2.9..4.2 across BTC/ETH/SOL) weighted mid-episode rebound bars, whereas L2 fixed-hold triggered on the FIRST crossing bar of 2022 systemic crash onsets (Luna May 5/9 -16.8%/-41.0%, Celsius Jun 12 -23.1%, CPI Sep 13 -11.3%/-14.0%). Delaying entry +12h skips the crash leg and jumps EW-3M +26.7R -> +45.3R (BTC +15.1R -> +37.1R, ETH +22.1R -> +36.7R, SOL +42.7R -> +62.0R) — flagged as an untested W2 post-flush dispersion hypothesis, NOT swapped in W1.",
            "Data/physics hygiene findings: (1) 1 delayed SOLUSDT spot 5m bar in 2021-12 had available_ms = close_ms + 476ms (dropped strictly pre-aggregation); (2) top_ls_pos_ratio in oi_metrics is 87.3% null in 2022 across BTC/ETH/SOL (disqualifying rv_top_ls); (3) 24-sym PIT cache masked MATIC dead tail & pre-listing bars and clipped 13h 2022-03-07 OI archive glitch.",
        ],
    }

    (EVIDENCE_DIR / "FAM04_W1_L4_RV_SUMMARY.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )

    # Top L1 tables for MD
    top_a = sorted(
        [r for r in l1["subaxis_a"] if r["grid"] == "4h"],
        key=lambda r: (r["pos_net_years"], r["best_hac_t"]),
        reverse=True,
    )[:10]
    top_b = sorted(
        [r for r in l1["subaxis_b_direct"] if r["grid"] == "4h"],
        key=lambda r: (r["pos_net_years"], r["best_hac_t"]),
        reverse=True,
    )[:10]

    lines = [
        "# FAM-04 / W1-L4-MAJORS-RV-AND-BREADTH — L1 + L2 Research & Falsification Report",
        "",
        f"- **Generated (UTC)**: `{summary['generated_utc']}`",
        f"- **Disposition**: **`{disposition}`** (T07: `{t07_disp}`, T08: `{t08_disp}`)",
        "- **Reserved L2 Trials**: `T07`, `T08` — **Used**: `T07`, `T08` (**Refunded**: none)",
        "- **Data Tier & Window**: `discovery` ONLY (`2021-12` causal warmup; `2022-01-01 .. 2024-12-31` evaluation; zero access to selection/internal_audit/holdout)",
        "- **Evaluation Harness**: `quant_research.step4.lanes.common.eval_harness` (k+1 open fill `open_ms >= decision_ms`, 10 bp/side adverse Taker per leg, exact `mark_klines` settled funding preserving SOL 2/4/8h cadence, <=21d max hold, zero compounding)",
        "- **24-Sym Breadth Cache**: `/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet` (PIT-masked via `universe.build_pit_tradable_mask`)",
        "",
        "## 1. Hard Physics & Data Hygiene Audit",
        "- **Strict Causality (`available_ms <= decision_ms`)**: Enforced on every 5m->1h aggregation and every `causal_asof_join` (OI `+5m` conservative availability, funding settlement timestamps, and 24-sym breadth panel).",
        "- **SOL Spot 5m Late Bar Caught**: `SOLUSDT` spot 5m `2021-12` contains 1 bar (`open_ms=1640321700000`) with `available_ms = close_ms + 476 ms`; dropped strictly before 1h aggregation.",
        "- **OI Top-Trader L/S 2022 Gap**: `sum_toptrader_long_short_ratio` (`top_ls_pos_ratio`) is **87.3% null in 2022** across BTC/ETH/SOL, disqualifying `rv_top_ls` despite high L1 t-stats dominated by 2023–2024.",
        "- **Funding Settlement Cadence & Mark Join**: `funding.mark_price` is 100% null; joined causally to `mark_klines`. `SOLUSDT` exhibits variable `2h` (99 rows), `4h` (2 rows), and `8h` (3,355 rows) settlements; all L1 funding features use exact cumulative settled funding sums, and L2 uses `FundingLedger`.",
        "- **24-Sym PIT Masking & OI Glitch**: `MATICUSDT` dead tail masked from `2024-09-04T10:00Z`; pre-listing bars masked (`APT/ARB/OP/SUI`); raw OI archive 13h glitch on `2022-03-07` clipped (`[-0.3, 0.3]`) in L1.",
        "",
        "## 2. L1 Scan Summary (0 L2 Trials)",
        f"Evaluated **{l1['subaxis_a_count']}** Sub-axis A (RV pairs: `ETH/BTC`, `SOL/BTC`, `SOL/ETH`) specs, **{l1['subaxis_b_direct_count']}** Sub-axis B direct 24-sym breadth specs, and **{l1['subaxis_b_cond_count']}** Sub-axis B trend-x-breadth conditional gates across 1h & 4h grids (`H = 12/24/72/168/336h`) using executable `k+1 open -> k+1+H open` total returns (price + exact funding) and Newey-West HAC t-stats.",
        "",
        "### Top L1 Sub-axis A (4h grid, 0.5/0.5=1.0x portfolio vs 20bp RT / 40bp 1:1 spread RT)",
        "| Pair | Signal | H | Dir | Gross (Port/1:1) | Net (Port) | HAC t | Non-ov t (n) | L / S (bp) | 22 / 23 / 24 (bp) |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in top_a:
        yr = r["by_year"]
        lines.append(
            f"| {r['target']} | `{r['signal']}` | {r['horizon_h']}h | {r['orient']} | "
            f"{r['best_gross_bp']:+.1f} / {r['spread_1to1_gross_bp']:+.1f}bp | {r['best_net_bp']:+.1f}bp | "
            f"{r['best_hac_t']:+.2f} | {r['nonov_t']:+.2f} ({r['nonov_n']}) | "
            f"{r['long_gross_bp']:+.0f} / {r['short_gross_bp']:+.0f} | "
            f"{yr['2022']['gross_bp']:+.0f} / {yr['2023']['gross_bp']:+.0f} / {yr['2024']['gross_bp']:+.0f} |"
        )

    lines += [
        "",
        "### Top L1 Sub-axis B Direct (4h grid, 1.0x major vs 20bp RT)",
        "| Major | Signal | H | Dir | Gross (bp) | Net (bp) | HAC t | Non-ov t (n) | L / S (bp) | 22 / 23 / 24 (bp) |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in top_b:
        yr = r["by_year"]
        lines.append(
            f"| {r['target']} | `{r['signal']}` | {r['horizon_h']}h | {r['orient']} | "
            f"{r['best_gross_bp']:+.1f}bp | {r['best_net_bp']:+.1f}bp | "
            f"{r['best_hac_t']:+.2f} | {r['nonov_t']:+.2f} ({r['nonov_n']}) | "
            f"{r['long_gross_bp']:+.0f} / {r['short_gross_bp']:+.0f} | "
            f"{yr['2022']['gross_bp']:+.0f} / {yr['2023']['gross_bp']:+.0f} / {yr['2024']['gross_bp']:+.0f} |"
        )

    lines += [
        "",
        "### Key L1 Structural Takeaways",
        "- **Sub-axis A (`ETH/BTC` dead; `SOL/BTC` `rv_prem_72h` sole full-coverage candidate)**: `rv_top_ls` is disqualified by 87.3% 2022 null rate; `rv_oi_chg`, `rv_spot_perp_cvd`, `rv_mom`, and `rv_resid_mom` fail to clear 40bp 2-leg spread cost consistently across years. `SOL/BTC rv_prem_72h` (REV) was the strongest clean full-coverage RV mechanism (72h/168h drift-adjusted L1 `t=+2.07/+2.01`, positive price + funding carry across 2022/2023/2024, autocorrelation half-life ~60h) -> promoted to **T07**.",
        "- **Sub-axis B (`ret_dispersion_24h` dominates; conditional gates fail 2022)**: 24-sym `ret_dispersion_24h` (z>=+1.25 long-only) showed broad L1 edge across ALL 3 majors and ALL 3 years at 24h–72h (BTC `+131bp t=+2.91`, ETH `+137bp t=+2.89`, SOL `+333bp t=+4.17`; 21–27/36 positive months; beats own-asset `rvol_24h`, which was negative in 2022 across all 3 majors). Breadth-gated trend rules (`B_COND`) failed 2022 bear market (`yr+=2/3`). `ret_dispersion_24h` promoted to **T08**.",
        "",
        "## 3. L2 Execution Results (Trials T07 & T08)",
        "| Trial / Target | Tr | Net% (1x) | NetR | R/DD | MaxDD (%/R) | WR | Payoff | BE (bp/s) | LBTO R (%) | LBWO R (%) | By-Year R (22/23/24) | Long vs Short | Hold (med/max) | Perm p (circ/blk) |",
        "|---|---:|---:|---:|---:|---|---:|---:|---:|---|---|---|---|---|---|",
        _row_md("T07:SOL_BTC (prim)", t07["pairs"]["SOL_BTC"]["metrics"], t07["pairs"]["SOL_BTC"]["falsification"]),
        _row_md("T07:SOL_ETH (xfer)", t07["pairs"]["SOL_ETH"]["metrics"], t07["pairs"]["SOL_ETH"]["falsification"]),
        _row_md("T07:ETH_BTC (xfer)", t07["pairs"]["ETH_BTC"]["metrics"], eth_btc_f),
        _row_md("T08:EW_3MAJORS (prim)", t08["equal_weight_3majors"]["metrics"], t08["equal_weight_3majors"]["falsification"]),
        _row_md("T08:BTCUSDT", t08["symbols"]["BTCUSDT"]["metrics"], t08["symbols"]["BTCUSDT"]["falsification"]),
        _row_md("T08:ETHUSDT", t08["symbols"]["ETHUSDT"]["metrics"], t08["symbols"]["ETHUSDT"]["falsification"]),
        _row_md("T08:SOLUSDT", t08["symbols"]["SOLUSDT"]["metrics"], t08["symbols"]["SOLUSDT"]["falsification"]),
        "",
        "## 4. Falsification Suite Results",
        "| Trial / Target | Base (R) | +1h | +3h | +12h | +48h | Inversion | 2x Adv Fund | OwnVol Placebo | Circ Perm p (z) | Block Perm p (z) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    def _falsif_row(label: str, m: dict[str, Any], f: dict[str, Any]) -> str:
        ds = f["delay_sweep"]
        ov = (
            f"{f['own_vol_placebo']['net_R']:+.2f}R"
            if "own_vol_placebo" in f
            else "n/a"
        )
        pc = f["perm_circular"]
        pb = f["perm_block"]
        return (
            f"| {label} | {m['net_R']:+.2f}R | {ds['+1h']['net_R']:+.2f}R | {ds['+3h']['net_R']:+.2f}R | "
            f"{ds['+12h']['net_R']:+.2f}R | {ds['+48h']['net_R']:+.2f}R | {f['inversion']['net_R']:+.2f}R | "
            f"{f['adverse_funding_2x']['net_R']:+.2f}R | {ov} | "
            f"{pc['p_value_net_R']:.4f} ({pc['z_net_R']:+.2f}) | {pb['p_value_net_R']:.4f} ({pb['z_net_R']:+.2f}) |"
        )

    lines.append(_falsif_row("T07:SOL_BTC", t07["pairs"]["SOL_BTC"]["metrics"], t07["pairs"]["SOL_BTC"]["falsification"]))
    lines.append(_falsif_row("T07:SOL_ETH", t07["pairs"]["SOL_ETH"]["metrics"], t07["pairs"]["SOL_ETH"]["falsification"]))
    if eth_btc_f:
        lines.append(_falsif_row("T07:ETH_BTC", t07["pairs"]["ETH_BTC"]["metrics"], eth_btc_f))
    lines.append(_falsif_row("T08:EW_3MAJORS", t08["equal_weight_3majors"]["metrics"], t08["equal_weight_3majors"]["falsification"]))
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        lines.append(_falsif_row(f"T08:{sym}", t08["symbols"][sym]["metrics"], t08["symbols"][sym]["falsification"]))

    lines += [
        "",
        "## 5. Scientific Autopsy & Disposition",
        "### T07 (`KILL` — Market-Neutral Majors RV)",
        "- **Primary `SOL/BTC` fails every robustness gate**: `R/DD = 0.25`, `MaxDD = 40.44%`, `LBTO = -3.83R` (entire net profit depends on 1 trade), 2022 (`-14.2R`) and 2023 (`-0.4R`) negative, permutation p-values `0.286` (circular) / `0.226` (block), and 2x adverse funding drops net R from `+6.21R` to `+1.16R`.",
        "- **Cross-pair checks**: `SOL/ETH` fails identically (`R/DD = 0.37`, `LBTO = -2.82R`, `perm p = 0.296 / 0.219`). Notably, `ETH/BTC` (secondary cross-pair transfer check under the exact same zero-tuned rule) **passed every falsification test** (`+22.77% / +32.79R`, `R/DD = 2.04`, `MaxDD = 11.57%`, `LBTO = LBWO = +19.76R`, clean monotonic delay decay `+32.79R -> +30.75R [+1h] -> +23.23R [+3h] -> +15.23R [+12h] -> +3.25R [+48h]`, inversion `-91.40R`, 2x adverse funding `+22.49R`, `circ/blk perm p = 0.033 / 0.013`). However, all profit is one-sided (`S = +38.3R` short ETH / long BTC vs `L = -5.5R`), `2022` is `-2.7R`, `BE = 21.4 bp/s` is thin for 2-leg execution, and `SOL_BTC` was the pre-registered primary pair — so we strictly keep `T07` as **`KILL`** for W1 and log `ETH/BTC` short-premium timing as a borderline W2 research note (NOT promoted post-hoc).",
        "- **Structural takeaway**: Paying 20bp portfolio (40bp 1:1 spread) taker RT cost on majors RV pairs leaves insufficient risk-adjusted edge; moreover, entering on first z-score threshold crossing catches falling knives (delay `+48h` improves `SOL/BTC` from `+6.21R` to `+25.89R`).",
        "",
        "### T08 (`KILL` — 24-Sym Cross-Sectional Dispersion Expansion -> Majors)",
        "- **Portfolio `EW_3MAJORS` fails strict L2 & falsification**: `R/DD = 1.09`, `MaxDD = 90.85%`, `2022 = -15.7R`, `circ_p = 0.113 / blk_p = 0.086` (`BTC p = 0.359`, `ETH p = 0.123`). Although `SOLUSDT` passes permutation (`p = 0.037 / 0.027`, `+42.73R`, `BE = 79.9 bp/s`) and strongly beats own-vol placebo (`+42.7R` vs `+12.1R`; `ETH +22.1R` vs `-7.6R`), `108.9%` MaxDD and `-14.6R` in 2022 make the raw threshold-onset spec uninvestable.",
        "- **Exact Root Cause of L1-vs-L2 Divergence (Event-Onset Collision)**:",
        "  1. In L1, averaging over all overlapping `z_disp >= 1.25` bars heavily weighted mid/late-episode bars (12h–48h after shock onset), producing strong 2022 returns (`+40 / +98 / +258 bp` at 72h).",
        "  2. In L2 (`exit_on_flat=False, hold_bars=72`), trades entered on the **first bar** `z_disp` crossed `1.25` — directly into the initial crash leg of 2022 systemic liquidations (`2022-05-05` & `2022-05-09` Luna `-16.8%` BTC / `-41.0%` SOL; `2022-06-12` Celsius `-23.1%` BTC; `2022-09-13` CPI `-11.3%` / `-14.0%`).",
        "  3. Confirming this exact mechanism, delaying entry by `+12h` skips the initial crash leg and jumps performance across **every** major: `EW_3M +26.66R -> +45.25R` (`BTC +15.13R -> +37.11R`, `ETH +22.12R -> +36.66R`, `SOL +42.73R -> +61.99R`).",
        "- **W2 Research Note (Untested, NOT Swapped in W1)**: 24-sym cross-sectional dispersion genuinely carries signal beyond own-asset vol (especially on SOL/ETH), but ONLY **after** dispersion peaks or stabilizes (post-flush confirmation / `+12h` lag, or paired with a breadth-stabilization filter). We strictly do NOT re-tune T08 in W1 and formally close FAM-04 as **`KILL`** for W1.",
        "",
        "## 6. Artifacts & Code",
        "- Code: `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l4_rv/{__init__,majors_panel,l1_scan,l1_deepdive,run_l2_eval,build_report}.py`",
        "- Evidence: `/root/workspace/quant/evidence/PKG-STEP4-W1-L4-RV/{FAM04_W1_L4_RV_REPORT.md,FAM04_W1_L4_RV_SUMMARY.json,l1_scan_results.json,l2_trials_T07_T08.json}`",
    ]

    (EVIDENCE_DIR / "FAM04_W1_L4_RV_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("Wrote FAM04_W1_L4_RV_REPORT.md and FAM04_W1_L4_RV_SUMMARY.json")


if __name__ == "__main__":
    build_report()
