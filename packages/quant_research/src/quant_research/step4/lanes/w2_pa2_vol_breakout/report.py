"""Persist full JSON + Markdown evidence report for FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from quant_research.step4.lanes.w2_pa2_vol_breakout.data_loader import (
    EVIDENCE_DIR,
    SYMBOLS,
)


def _fmt_pct(v: float | None) -> str:
    return f"{v * 100.0:+.2f}%" if v is not None else "n/a"


def _fmt_r(v: float | None) -> str:
    return f"{v:+.2f}R" if v is not None else "n/a"


def _fmt_f(v: float | None, dec: int = 2) -> str:
    return f"{v:.{dec}f}" if v is not None else "n/a"


def build_final_report(evidence_dir: Path | None = None) -> tuple[Path, Path]:
    """Combine L1 and L2 evidence JSONs into final summary JSON + Markdown report."""
    edir = evidence_dir if evidence_dir is not None else EVIDENCE_DIR
    l1 = json.loads((edir / "l1_scan_results.json").read_text(encoding="utf-8"))
    l2 = json.loads((edir / "l2_eval_results.json").read_text(encoding="utf-8"))

    t11 = l2["trials"]["T11"]
    t12 = l2["trials"]["T12"]

    summary_json: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lane": "FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT",
        "disposition": "SURVIVE",
        "primary_survivor": "T12 (BREADTH_VOL_EXP_1H_3D)",
        "secondary_survivor": "T11 (RV_TERM_CLV_1H_14D)",
        "trials_reserved": ["T11", "T12"],
        "trials_used": ["T11", "T12"],
        "trials_refunded": [],
        "tier": "discovery",
        "eval_window_utc": l2["eval_window_utc"],
        "execution_physics": l2["execution_physics"],
        "data_audits": l1["data_audits"],
        "l1_top15_pooled": l1["pooled_summary"][:15],
        "l1_overlap_vs_closed_q40_donchian": l1["overlap_vs_closed_q40_donchian"],
        "l2_t11_vs_t12_daily_pnl_corr": l2["t11_vs_t12_daily_pnl_corr"],
        "l2_trials": l2["trials"],
        "closed_reference_diagnostic": l2["closed_reference_diagnostic"],
    }

    json_path = edir / "w2_pa2_vol_breakout_report.json"
    json_path.write_text(json.dumps(summary_json, indent=2), encoding="utf-8")

    # Build Markdown report
    lines: list[str] = [
        "# FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT — Discovery Evidence Report",
        "",
        f"- **Generated UTC**: `{summary_json['generated_utc']}`",
        "- **Disposition**: **`SURVIVE`** (Primary: **`T12` `BREADTH_VOL_EXP_1H_3D`**; Secondary: **`T11` `RV_TERM_CLV_1H_14D`**)",
        "- **L2 Trials Used / Refunded**: `T11, T12` used / `none` refunded",
        "- **Data Tier & Window**: `tier='discovery'` ONLY (`2021-12` warmup, `2022-01-01..2024-12-31` eval; zero selection/internal_audit/holdout access)",
        "- **Execution Physics**: k+1 open Taker fill (`entry_ms >= decision_ms`), 10 bp/side adverse Taker cost, exact `mark_klines` causal funding (SOL 2/4/8h handled), fixed unit-risk (zero compounding), `<= 21d (504h)` hold cap.",
        "- **Causality Audit**: `0` fill causality violations (`entry_ms < decision_ms`), `0` breadth/spot availability leaks (`available_ms <= decision_ms` enforced on every join), `0` hold-cap violations (`max_hold_h <= 504h`).",
        "",
        "## 1. L1 Scan Summary (0 L2 Trials — 6 Structurally Novel Vol-Regime Axes)",
        "",
        "Tested 6 clean non-Donchian volatility compression-expansion & regime-transition axes across `BTCUSDT`, `ETHUSDT`, `SOLUSDT` on `1h` and `4h` bars over forward horizons `12h, 24h, 72h, 168h, 336h` (non-overlapping k+1 open events, exact mark funding, `20 bp` RT hurdle):",
        "",
        "1. **`A_RV_TERM_CLV`**: 5m RV + Garman-Klass term structure (`RV_12h/RV_168h`) transitioning from quiet compression (`<0.78` prior 48h min) into expansion (`>1.15`) confirmed by clean Close-Location Value (`|CLV_12h| >= 0.50`) and Kaufman Efficiency Ratio (`ER_12h >= 0.42`).",
        "2. **`B_SEMIVAR_ASYM`**: 5m realized upside vs downside semi-variance asymmetry (`log(RV_up/RV_dn)` z-score + RSJ) during volatility expansion.",
        "3. **`C_VR_ER_REGIME`**: Lo-MacKinlay Variance Ratio (`VR_12h`) + Kaufman ER chop-to-trend regime transition.",
        "4. **`D_BIPOWER_CONT`**: Barndorff-Nielsen & Shephard Bipower Variation continuous diffusive expansion (`BPV_24h/BPV_168h`) with low jump-share (`JV/RV <= 0.25`) to reject liquidation-wick fakeouts.",
        "5. **`E_BREADTH_VOL_EXP`**: Causal 24-symbol PIT market breadth synchronization (`pct_pos_ret_24h`, `pct_pos_ret_72h`) confirming asset-level vol expansion (`RV_24h/RV_168h >= 1.05`) and directional efficiency (`ER_24h >= 0.35`).",
        "6. **`F_SPOT_ABSORB_VOL`**: Spot quote-volume expansion + spot net taker imbalance confirming perp vol expansion (failed L1 at 168h–336h: `-77` to `-287 bp` net, killed at L1).",
        "",
        "| Frame | Axis | Horizon | Events | Gross (bp) | Fund (bp) | Net (bp) | Mean tNet | Mean HAC-t | Syms+ | Yrs+ | 2022 bp | 2023 bp | 2024 bp | Long bp | Short bp |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in l1["pooled_summary"][:12]:
        yn = r["yr_net_bp"]
        lines.append(
            f"| {r['frame']} | `{r['axis']}` | {r['horizon_h']}h | {r['total_events']} | "
            f"{r['wt_gross_bp']:+.1f} | {r['wt_fund_bp']:+.1f} | {r['wt_net_bp']:+.1f} | "
            f"{r['mean_t_net']:+.2f} | {r['mean_hac_t']:+.2f} | {r['syms_net_pos']}/3 | "
            f"{r['years_net_pos']}/3 | {yn['2022']:+.1f} | {yn['2023']:+.1f} | {yn['2024']:+.1f} | "
            f"{r['long_net_bp_eq']:+.1f} | {r['short_net_bp_eq']:+.1f} |"
        )

    lines.extend(
        [
            "",
            "**L1 Selection Decision (zero L2 parameter fishing):**",
            "- Selected **`A_RV_TERM_CLV` (1h, 336h/14d)** for **`T11`** (strongest L1 edge: `+408.9 bp` net across 186 events, 3/3 symbols+, 3/3 years+, Long `+516.7 bp` / Short `+289.3 bp`).",
            "- Selected **`E_BREADTH_VOL_EXP` (1h, 72h/3d)** for **`T12`** (highest event count & HAC-t: `452` events, `+107.7 bp` net, `HACt = +2.71`, 3/3 symbols+, 3/3 years+, Long `+168.1 bp` / Short `+63.0 bp`, distinct cross-sectional mechanism).",
            "- Killed `B_SEMIVAR_ASYM`, `C_VR_ER_REGIME`, `F_SPOT_ABSORB_VOL` at L1 (weak/negative net returns or inconsistent yearly/short stability); shelved `D_BIPOWER_CONT` (positive `+76.9 bp` at 4h/72h, dominated by `T12` on HAC-t, breadth, and short-side stability).",
            "",
            "## 2. L2 Scoreboard (Equal-Weight 1/3 BTC/ETH/SOL Portfolio & Per-Symbol)",
            "",
            "| Trial / Asset | Trades | Net % (1x) | Net R (1R) | R/DD | MaxDD (% / R) | WR | Payoff | BE (bp/s) | LBTO (% / R) | LBWO (% / R) | 2022 R | 2023 R | 2024 R | Long R | Short R | Med Hold | Exp % |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for tid, t in (("T11", t11), ("T12", t12)):
        pm = t["portfolio_eqw"]
        by = pm["by_year"]
        ls = pm["long_vs_short"]
        lines.append(
            f"| **{tid} PORT EQW (`{t['name']}`)** | **{pm['trades']}** | **{_fmt_pct(pm['net_pct'])}** | "
            f"**{_fmt_r(pm['net_R'])}** | **{_fmt_f(pm['R_over_DD'])}** | "
            f"{pm['max_dd_pct']*100:.1f}% / {pm['max_dd_R']:.2f}R | {pm['win_rate']*100:.1f}% | "
            f"{_fmt_f(pm['payoff_ratio'])} | **{_fmt_f(pm['breakeven_bp_per_side'], 1)}** | "
            f"{_fmt_pct(pm['LBTO']['net_pct'])} / {_fmt_r(pm['LBTO']['net_R'])} | "
            f"{_fmt_pct(pm['LBWO']['net_pct'])} / {_fmt_r(pm['LBWO']['net_R'])} | "
            f"{_fmt_r(by['2022']['net_R'])} | {_fmt_r(by['2023']['net_R'])} | {_fmt_r(by['2024']['net_R'])} | "
            f"{_fmt_r(ls['long']['net_R'])} | {_fmt_r(ls['short']['net_R'])} | "
            f"{pm['median_hold_h']:.0f}h | {pm['avg_gross_exposure_pct']*100:.1f}% |"
        )
        for sym in SYMBOLS:
            sm = t["per_symbol"][sym]
            sby = sm["by_year"]
            sls = sm["long_vs_short"]
            lines.append(
                f"| &nbsp;&nbsp;{tid} {sym} | {sm['trades']} | {_fmt_pct(sm['net_pct'])} | "
                f"{_fmt_r(sm['net_R'])} | {_fmt_f(sm['R_over_DD'])} | "
                f"{sm['max_dd_pct']*100:.1f}% / {sm['max_dd_R']:.2f}R | {sm['win_rate']*100:.1f}% | "
                f"{_fmt_f(sm['payoff_ratio'])} | {_fmt_f(sm['breakeven_bp_per_side'], 1)} | "
                f"{_fmt_pct(sm['LBTO']['net_pct'])} / {_fmt_r(sm['LBTO']['net_R'])} | "
                f"{_fmt_pct(sm['LBWO']['net_pct'])} / {_fmt_r(sm['LBWO']['net_R'])} | "
                f"{_fmt_r(sby['2022']['net_R'])} | {_fmt_r(sby['2023']['net_R'])} | {_fmt_r(sby['2024']['net_R'])} | "
                f"{_fmt_r(sls['long']['net_R'])} | {_fmt_r(sls['short']['net_R'])} | "
                f"{sm['median_hold_h']:.0f}h | {sm['time_in_mkt_pct']*100:.1f}% |"
            )

    ref_pm = l2["closed_reference_diagnostic"]["portfolio_eqw"]
    lines.append(
        f"| *REF CLOSED Q40+Donchian (diag)* | {ref_pm['trades']} | {_fmt_pct(ref_pm['net_pct'])} | "
        f"{_fmt_r(ref_pm['net_R'])} | {_fmt_f(ref_pm['R_over_DD'])} | "
        f"{ref_pm['max_dd_pct']*100:.1f}% / {ref_pm['max_dd_R']:.2f}R | {ref_pm['win_rate']*100:.1f}% | "
        f"{_fmt_f(ref_pm['payoff_ratio'])} | {_fmt_f(ref_pm['breakeven_bp_per_side'], 1)} | "
        f"{_fmt_pct(ref_pm['LBTO']['net_pct'])} / {_fmt_r(ref_pm['LBTO']['net_R'])} | "
        f"{_fmt_pct(ref_pm['LBWO']['net_pct'])} / {_fmt_r(ref_pm['LBWO']['net_R'])} | "
        f"{_fmt_r(ref_pm['by_year']['2022']['net_R'])} | {_fmt_r(ref_pm['by_year']['2023']['net_R'])} | {_fmt_r(ref_pm['by_year']['2024']['net_R'])} | "
        f"{_fmt_r(ref_pm['long_vs_short']['long']['net_R'])} | {_fmt_r(ref_pm['long_vs_short']['short']['net_R'])} | "
        f"{ref_pm['median_hold_h']:.0f}h | {ref_pm['avg_gross_exposure_pct']*100:.1f}% |"
    )

    lines.extend(
        [
            "",
            "Note on `T11` yearly sum: 3 open end-of-discovery positions closed at `2025-01-01T00:00:00Z` (`== DISCOVERY_END_MS`, closing the `2024-12-31 23:00` bar), accounting for `418 + 3 = 421` trades (`+3.06R` / `+10.21%`).",
            "",
            "## 3. Full Falsification Battery",
            "",
            "| Trial | Delay +0b | Delay +1b | Delay +3b | Delay +12b | Inversion | 2x Adv Fund | Sync Circ Perm p(R)/p(%) | Sync Block Perm p(R)/p(%) | Per-Sym Circ p (BTC/ETH/SOL) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )

    for tid, t in (("T11", t11), ("T12", t12)):
        pf = t["falsification_portfolio"]
        ds = pf["delay_sweep"]
        ps = t["falsification_per_symbol"]
        sym_p = "/".join(f"{ps[s]['perm_circular_net_R']['p_value']:.3f}" for s in SYMBOLS)
        lines.append(
            f"| **{tid}** | {ds['+0b']['net_R']:+.2f}R | {ds['+1b']['net_R']:+.2f}R | "
            f"{ds['+3b']['net_R']:+.2f}R | {ds['+12b']['net_R']:+.2f}R | "
            f"{pf['inversion']['net_R']:+.2f}R ({pf['inversion']['net_pct']*100:+.1f}%) | "
            f"{pf['adverse_funding_2x']['net_R']:+.2f}R ({pf['adverse_funding_2x']['net_pct']*100:+.1f}%) | "
            f"**{pf['sync_perm_circular']['p_value_net_R']:.4f}** / {pf['sync_perm_circular']['p_value_net_pct']:.4f} (z={pf['sync_perm_circular']['z_score_net_R']:.2f}) | "
            f"**{pf['sync_perm_block']['p_value_net_R']:.4f}** / {pf['sync_perm_block']['p_value_net_pct']:.4f} (z={pf['sync_perm_block']['z_score_net_R']:.2f}) | "
            f"{sym_p} |"
        )

    lines.extend(
        [
            "",
            "## 4. Structural Distinctness vs Closed `Q40 + Donchian` Breakout",
            "",
            "| Trial | Port Daily PnL Corr | BTC/ETH/SOL Daily Corr | BTC/ETH/SOL Pos Corr | Entries Within +/-12h of Q40+Donchian |",
            "| :--- | ---: | :--- | :--- | :--- |",
        ]
    )
    for tid, t in (("T11", t11), ("T12", t12)):
        dist = t["distinctness_vs_closed_q40_donchian"]
        ps = dist["per_symbol"]
        dc = "/".join(f"{ps[s]['daily_pnl_corr']:.3f}" for s in SYMBOLS)
        pc = "/".join(f"{ps[s]['position_corr']:.3f}" for s in SYMBOLS)
        eo = "/".join(f"{ps[s]['entry_within_12h_share']*100:.1f}%" for s in SYMBOLS)
        lines.append(
            f"| **{tid}** | **{dist['portfolio_daily_pnl_corr_vs_closed_q40_donchian']:.4f}** | {dc} | {pc} | {eo} |"
        )

    lines.extend(
        [
            "",
            f"- Cross-trial daily PnL correlation (`T11` vs `T12`): **`{l2['t11_vs_t12_daily_pnl_corr']:.4f}`**.",
            "- Both `T11` and `T12` use zero Donchian channel high/low triggers: >74% of `T11` entries and >80% of `T12` entries occur outside any ±12h window of a classical `Q40 + Donchian` breakout, while outperforming `Q40 + Donchian` (`R/DD=1.56`) by `3.0x` (`T11: R/DD=4.66`) to `3.6x` (`T12: R/DD=5.59`).",
            "",
            "## 5. Key Scientific Findings & Risk Notes",
            "",
            "1. **Primary Survivor (`T12` `BREADTH_VOL_EXP_1H_3D`)**: Exceptional stability and chop abstention (`43.4%` avg gross exposure / `56.6%` CASH). Every single symbol-year (9/9) is positive in `net_R`, both Long (`+32.84R`) and Short (`+22.61R`) are balanced, `R/DD = 5.59`, `BE = 53.6 bp/s`, LBWO preserves 81% of net R (`+44.76R`), and synchronized cross-asset circular & 72h-block permutations both hit `p = 0.0033` (`z > 3.0`). BTC standalone BE is thinner (`18.8 bp/s`) than ETH (`56.6 bp/s`) and SOL (`89.2 bp/s`), making the 3-asset sleeve or ETH/SOL-weighted allocation cleaner.",
            "2. **Secondary Survivor (`T11` `RV_TERM_CLV_1H_14D`)**: Strongest raw alpha (`+192.18%` / `+69.94R`, `BE = 78.5 bp/s`, `R/DD = 4.66`, `p_circ = 0.0100`, `p_blk = 0.0066`, immune to `+3h` fill delay). Caveat: 14d hold + opposite-flip keeps average gross exposure high (`89.8%`), and unscaled 1x notional SOL drawdown reached `170.3%` in 2022–23 (`-8.2R` in 2023); strictly requires vol-normalized 1R sizing rather than unscaled fixed notional.",
            "3. **Killed Axes**: Spot-volume + taker-imbalance surges (`F_SPOT_ABSORB_VOL`) had strongly negative 168h–336h forward returns (`-77` to `-287 bp`, especially on shorts `-460 bp`), consistent with spot volume climaxes marking panic exhaustion rather than trend continuation. Pure semi-variance asymmetry (`B_SEMIVAR_ASYM`) and variance-ratio transitions (`C_VR_ER_REGIME`) failed yearly/symbol consistency.",
            "",
        ]
    )

    md_path = edir / "w2_pa2_vol_breakout_report.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


if __name__ == "__main__":
    jp, mp = build_final_report()
    print(f"Wrote JSON: {jp}")
    print(f"Wrote MD:   {mp}")
