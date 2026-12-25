"""Persist full JSON + Markdown research report for FAM-07 / W2-PA3-SWING-RANGE-MR."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from quant_research.step4.lanes.w2_pa3_swing_mr.data_panel import MAJORS

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA3-SWING-MR")


def _fmt_num(val: float | None, fmt: str = "+.2f", suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{val:{fmt}}{suffix}"


def _build_l2_table_rows(l2_data: dict[str, Any]) -> list[str]:
    lines = [
        "| Trial | Slice | Trades | Net % (1x) | Net R (1R) | R/DD | MaxDD (% / R) | WR | Payoff | BE (bp/s) | LBTO (R) | LBWO (R) | 2022 / 2023 / 2024 (R) | L / S (N) | Hold h (med/max) | TiM % |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|",
    ]
    for tid in ("T13", "T14"):
        obj = l2_data[tid]
        slices = [("EQW_3MAJ", obj["portfolio_eqw_3majors"])] + [
            (sym, obj["per_symbol"][sym]["metrics"]) for sym in MAJORS
        ]
        for label, m in slices:
            by = m["by_year"]
            yr_r = f"{by['2022']['net_R']:+.1f} / {by['2023']['net_R']:+.1f} / {by['2024']['net_R']:+.1f}"
            ls = m["long_vs_short"]
            ls_s = f"{ls['long']['trades']} / {ls['short']['trades']}"
            lines.append(
                f"| {tid} | {label} | {m['trades']} | {m['net_pct']*100:+.1f}% | "
                f"{m['net_R']:+.2f}R | {_fmt_num(m['R_over_DD'], '.2f')} | "
                f"{m['max_dd_pct']*100:.1f}% / {m['max_dd_R']:.1f}R | "
                f"{m['win_rate']*100:.1f}% | {_fmt_num(m['payoff_ratio'], '.2f')} | "
                f"{_fmt_num(m['breakeven_bp_per_side'], '.1f')} | "
                f"{m['LBTO']['net_R']:+.1f}R | {m['LBWO']['net_R']:+.1f}R | "
                f"{yr_r} | {ls_s} | {m['median_hold_h']:.0f} / {m['max_hold_h']:.0f} | "
                f"{m['time_in_mkt_pct']*100:.1f}% |"
            )
    return lines


def _build_falsification_rows(l2_data: dict[str, Any]) -> list[str]:
    lines = [
        "| Trial | Slice | Delay +0/+1/+3/+12h (R) | Delay +0/+1/+3/+12b4h (R) | Inversion (R) | 2x Adv Fund (R) | p_circ (R) | p_circ (%) | p_block7d (R) | Verdict |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    verdicts = {
        "T13": "KILL (R/DD=0.86, -93% at +1h delay)",
        "T14": "KILL (fails perm p=0.19/0.27, ETH LBTO -10.7R)",
    }
    for tid in ("T13", "T14"):
        obj = l2_data[tid]
        pf = obj["portfolio_falsification"]
        d1 = pf["delay_sweep_1h"]
        d4 = pf["delay_sweep_4h"]
        d1_s = " / ".join(f"{d1[k]['net_R']:+.2f}" for k in ("+0h", "+1h", "+3h", "+12h"))
        d4_s = " / ".join(
            f"{d4[k]['net_R']:+.2f}"
            for k in ("+0b4h(0h)", "+1b4h(4h)", "+3b4h(12h)", "+12b4h(48h)")
        )
        lines.append(
            f"| {tid} | **EQW_3MAJ** | {d1_s} | {d4_s} | "
            f"{pf['inversion']['net_R']:+.1f}R | {pf['adverse_funding_2x']['net_R']:+.1f}R | "
            f"{pf['perm_sync_circular']['net_R']['p_value']:.3f} | "
            f"{pf['perm_sync_circular']['net_pct']['p_value']:.3f} | "
            f"{pf['perm_sync_block7d']['net_R']['p_value']:.3f} | {verdicts[tid]} |"
        )
        for sym in MAJORS:
            sf = obj["per_symbol"][sym]["falsification"]
            sd1 = sf["delay_sweep_1h"]
            sd4 = sf["delay_sweep_4h"]
            sd1_s = " / ".join(f"{sd1[k]['net_R']:+.2f}" for k in ("+0h", "+1h", "+3h", "+12h"))
            sd4_s = " / ".join(
                f"{sd4[k]['net_R']:+.2f}"
                for k in ("+0b4h(0h)", "+1b4h(4h)", "+3b4h(12h)", "+12b4h(48h)")
            )
            lines.append(
                f"| {tid} | {sym} | {sd1_s} | {sd4_s} | "
                f"{sf['inversion']['net_R']:+.1f}R | {sf['adverse_funding_2x']['net_R']:+.1f}R | "
                f"{sf['perm_circular_net_R']['p_value']:.3f} | "
                f"{sf['perm_circular_net_pct']['p_value']:.3f} | "
                f"{sf['perm_block7d_net_R']['p_value']:.3f} | — |"
            )
    return lines


def _build_l1_overview_rows(l1_data: dict[str, Any], s2_data: dict[str, Any]) -> list[str]:
    lines = [
        "| Spec | Axis | TF | Best H | N | Gross (bp) | Net20 (bp) | t_net | WR | 22/23/24 Net (bp) | Crash22 (N/bp) | L1 Verdict |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---|---|---|",
    ]

    def _add_spec(name: str, obj: dict[str, Any], force_h: str | None = None) -> None:
        horizons = obj["horizons"]
        if force_h and force_h in horizons:
            best_h = force_h
        else:
            best_h = max(
                (h for h, st in horizons.items() if st["n"] > 0),
                key=lambda h: horizons[h]["t_net"],
            )
        st = horizons[best_h]
        by = st["by_year_net_bp"]
        yr = f"{by['2022']:+.0f}/{by['2023']:+.0f}/{by['2024']:+.0f}"
        cr = f"{st['crash_2022_n']}/{st['crash_2022_net_bp']:+.0f}"
        if st["mean_net_bp"] > 20 and st["pos_years"] == 3 and st["pos_syms"] == 3:
            v = "PASS_L1"
        elif st["mean_net_bp"] > 0:
            v = "WEAK/MIXED"
        else:
            v = "FAIL_L1"
        lines.append(
            f"| {name} | {obj['axis']} | {obj['timeframe']} | {best_h} | {st['n']} | "
            f"{st['mean_gross_bp']:+.0f} | {st['mean_net_bp']:+.0f} | {st['t_net']:+.2f} | "
            f"{st['win_rate']*100:.1f}% | {yr} | {cr} | {v} |"
        )

    for name, obj in l1_data["specs"].items():
        _add_spec(name, obj)
    for name in (
        "S1_REENTER_VWAP72_2S_4H",
        "S2_REENTER_VWAP168_LONG_4H",
        "S6_RECLAIM_LOW_14D_4H",
        "S11_POSTCAP_12HBASE_4H",
        "S12_POSTCAP_12HBASE_FUND_4H",
        "S13_MACRO_ALIGN_PULLBACK_4H",
        "S15_BEAR_ONLY_BLOWOFF_S_4H",
    ):
        if name in s2_data["specs"]:
            _add_spec(name, s2_data["specs"][name])
    return lines


def generate_reports() -> dict[str, Any]:
    l1_data = json.loads((OUT_DIR / "l1_scan_results.json").read_text(encoding="utf-8"))
    s2_data = json.loads((OUT_DIR / "l1_stage2_probe.json").read_text(encoding="utf-8"))
    l2_data = json.loads((OUT_DIR / "l2_results.json").read_text(encoding="utf-8"))

    summary = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lane": "FAM-07 / W2-PA3-SWING-RANGE-MR",
        "disposition": "KILL",
        "trials_reserved": ["T13", "T14"],
        "trials_used": ["T13", "T14"],
        "trials_refunded": [],
        "tier": "discovery (2021-12 warmup, 2022-01..2024-12 eval)",
        "universe": list(MAJORS),
        "hard_physics": {
            "execution": "k+1 open Taker fill (open_ms >= decision_ms), zero k0 Maker fills",
            "cost_bp_per_side": 10.0,
            "funding": "eval_harness.build_funding_ledger (mark_klines join; handles SOL 2/4/8h)",
            "sizing": "fixed unit-risk (1R) & 1.0x fixed-notional %, zero compounding",
            "max_hold_h": 504,
        },
        "trial_verdicts": {
            "T13": {
                "name": "W2_PA3_T13_SFP14D_RECLAIM_4H",
                "disposition": "KILL",
                "reason": (
                    "Real fast liquidity-sweep snapback (p_circ%=0.010, p_blkR=0.040, 3/3 years, "
                    "3/3 symbols, +155bp in 2022 crashes), but KILLED by sub-1.0 R/DD (0.86; "
                    "BTC 0.37, ETH 0.42) and catastrophic +1h delay collapse (+4.03R -> +0.28R, -93%)."
                ),
                "eqw_metrics": l2_data["T13"]["portfolio_eqw_3majors"],
                "eqw_falsification": l2_data["T13"]["portfolio_falsification"],
            },
            "T14": {
                "name": "W2_PA3_T14_VWAP168_REENTER_4H",
                "disposition": "KILL",
                "reason": (
                    "Delay-tolerant (+13.06R -> +11.03R at +3h, BE 97.4 bp/s), but KILLED by "
                    "failing synchronized circular & 7d-block permutation nulls vs unconditional "
                    "long drift (p_circR=0.186, p_blkR=0.269, p_circ%=0.113) and ETH collapse "
                    "(R/DD=0.23, LBTO=-10.7R, negative in 2023/2024, p=0.488)."
                ),
                "eqw_metrics": l2_data["T14"]["portfolio_eqw_3majors"],
                "eqw_falsification": l2_data["T14"]["portfolio_falsification"],
            },
        },
        "key_findings": [
            "Range-regime outer-band swing MR (Axis A, E3, S1) is negative gross before fees (-1 to -112bp) because outer-band hits after low-ER compression are volatility breakouts, not reversions.",
            "Short-side blowoff exhaustion & failed-breakout fades (Axis D, C2, E2, S15) fail catastrophically gross of fees (-81 to -536bp), even when restricted to macro bear markets (close < ema_720h).",
            "Post-capitulation 4h-12h stabilization (Axis B, E1, F1, S11) remains a dead-cat bounce trap during 2022 multi-day cascades (Crash22 -438 to -1284bp); OI-flush conditioning worsens returns.",
            "Funding-washout conditioning (F2, S12) turns 72h/168h positive solely via the settled-funding term (already owned by FAM-01), with zero orthogonal price-stabilization alpha (S11=-77bp vs S12=+73bp at 72h).",
            "Both L2 candidates (T13 14d SFP reclaim, T14 ER-gated 7d VWAP re-entry) fail institutional survival bars under full falsification; FAM-07 is cleanly KILLED.",
        ],
        "artifacts": {
            "l1_scan_json": str(OUT_DIR / "l1_scan_results.json"),
            "l1_stage2_json": str(OUT_DIR / "l1_stage2_probe.json"),
            "l2_results_json": str(OUT_DIR / "l2_results.json"),
            "summary_json": str(OUT_DIR / "summary_report.json"),
            "markdown_report": str(OUT_DIR / "W2_PA3_SWING_MR_REPORT.md"),
        },
    }

    (OUT_DIR / "summary_report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    drift = s2_data["unconditional_long_drift"]
    md_lines = [
        "# FAM-07 / W2-PA3-SWING-RANGE-MR — Final Discovery Research Report",
        "",
        f"- **Generated (UTC):** {summary['generated_utc']}",
        "- **Disposition:** **KILL**",
        "- **Reserved L2 Trials:** T13, T14 — **Used:** T13, T14 — **Refunded:** None",
        "- **Scope & Data:** `BTCUSDT`, `ETHUSDT`, `SOLUSDT` | Discovery tier ONLY (`2021-12` warmup, `2022-01-01..2024-12-31` eval) via `dev_loader` | `TRADE_MODE=DISABLED`",
        "- **Hard Physics:** `feature.available_ms <= decision_ms` enforced via `eval_harness.causal_asof_join`; `k+1` open Taker fill (10 bp/side = 20 bp RT); exact `mark_klines` funding via `eval_harness.FundingLedger` (handles SOL 2/4/8h); fixed unit-risk (no compounding); `<= 21d` (504h) hold cap.",
        "",
        "## 1. Executive Verdict",
        "",
        "**FAM-07 / W2-PA3-SWING-RANGE-MR is KILLED.** Across 37 causal L1 specifications covering 6 distinct Swing/Range & Post-Capitulation MR axes (on 1h and 4h bars, with 24-sym PIT breadth and OI/funding conditioning checks) plus 2 reserved L2 trials (`T13`, `T14`) through the shared `eval_harness`, no pure price-action mean-reversion or range-trading specification survives institutional execution latency, risk-adjusted return, and permutation falsification bars at 10 bp/side Taker costs.",
        "",
        "## 2. Unconditional Long Drift Benchmark (Discovery 2022–2024, Pooled BTC/ETH/SOL)",
        "",
        "| Horizon | N (Non-Overlap) | Gross (bp) | Net 20bp (bp) | Funding (bp) | 2022 / 2023 / 2024 Net (bp) |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for h_key, st in drift.items():
        by = st["by_year_net_bp"]
        md_lines.append(
            f"| {h_key} | {st['n']} | {st['mean_gross_bp']:+.1f} | {st['mean_net_bp']:+.1f} | "
            f"{st['mean_fund_bp']:+.1f} | {by['2022']:+.0f} / {by['2023']:+.0f} / {by['2024']:+.0f} |"
        )

    md_lines += [
        "",
        "## 3. L1 Scan Summary (0 L2 Trials — Best Horizon per Spec, Declustered Non-Overlapping Events)",
        "",
        *_build_l1_overview_rows(l1_data, s2_data),
        "",
        "### Key Structural Findings from L1",
        "1. **Wave 1 Knife Lesson Confirmed (`CTRL_NAIVE_DIP_1H`)**: Naive `ret_24h_z < -2.5` loses `-156 bp` net at 72h (`Crash22 = -712 bp`) and `-158 bp` at 168h (`Crash22 = -1776 bp`).",
        "2. **Range-Regime Outer-Band MR (`A1–A4`, `E3`, `S1`) Fails Gross of Fees**: Low-ER (`<0.22`) / high-Choppiness (`>55`) outer VWAP crossings are volatility-compression breakouts (`-1` to `-112 bp` gross at 4h–72h, `t_net = -7.83` to `-2.51`).",
        "3. **Short-Side Blowoff & Exhaustion Fades (`D1–D3`, `C2`, `E2`, `F3`, `S15`) Fail Catastrophically**: Upside climax followed by 4h lower-high pullback is bull-flag continuation (`D3` `-536 bp` at 168h; `D1` `-290 bp`; `C2` `-134 bp`), losing gross even when restricted strictly to macro bear markets (`S15`, `close < ema_720h`).",
        "4. **Post-Capitulation 4h–12h Stabilization (`B1–B3`, `E1`, `F1`, `S11`) Remains a Dead-Cat Bounce Trap**: Luna/Celsius/FTX cascades exhibit multiple 4h–12h higher-low bounces before leg 2 (`Crash22 = -438` to `-1284 bp`). OI-flush (`F1`) degrades results further (`-144 bp` at 168h).",
        "5. **Funding-Washout Ablation (`S11` vs `S12`)**: Adding `fr_z30d < -1.0` lifts 72h net from `-77 bp` (`S11`) to `+73 bp` (`S12`), proving the edge comes entirely from settled funding washout (already owned by FAM-01), not price stabilization.",
        "6. **Two Distinct Pure-PA Candidates Advanced to L2 (`T13`, `T14`)**: Only `S6_RECLAIM_LOW_14D_4H` (4h 14d failed-breakdown liquidity sweep, 12h hold, smooth monotonic plateau from 5d→21d, 3/3 years, 3/3 symbols, `+155 bp` in 2022 crashes) and `S2_REENTER_VWAP168_LONG_4H` (4h low-ER 7d-VWAP lower-band rejection re-entry, 168h hold, 3/3 years, 3/3 symbols) cleared L1 with positive excess over drift.",
        "",
        "## 4. L2 Scoreboard (`eval_harness`, 10 bp/side Taker + Exact Mark Funding)",
        "",
        "- **T13 (`W2_PA3_T13_SFP14D_RECLAIM_4H`)**: 4h Failed Breakdown below prior 14d (336h) low + bullish close reclaim (`ret_4h > 0`) → LONG, 12h hold.",
        "- **T14 (`W2_PA3_T14_VWAP168_REENTER_4H`)**: 4h Range-Regime (`er_168h < 0.30`) 7d-VWAP lower-band rejection re-entry (`min_12h z < -2.0` → `-1.3 < z < 0`, `ret_4h > 0`) → LONG, 168h hold.",
        "",
        *_build_l2_table_rows(l2_data),
        "",
        "## 5. Full L2 Falsification Battery (Delay, Inversion, 2x Adverse Funding, Circular & 7d-Block Permutations)",
        "",
        *_build_falsification_rows(l2_data),
        "",
        "### Why Both L2 Trials Are KILLED",
        "- **T13 (`KILL`)**: While synchronized permutation confirms a real fast liquidity-sweep rebound (`p_circ% = 0.010`, `p_blkR = 0.040`, `3/3` positive years, `inv = -14.9R`, `2xF = +3.8R`), the signal is **too thin and latency-fragile**: EQW `R/DD = 0.86` (BTC `0.37`, ETH `0.42`), negative skew (`PR = 0.86`), and **`+1h` execution delay wipes out 93% of net R (`+4.03R → +0.28R`, flipping to `-1.50R` at `+3h`)**. It cannot survive realistic Taker slippage.",
        "- **T14 (`KILL`)**: Despite attractive headline 1R/1x numbers (`+49.5%`, `+13.06R`, `R/DD = 1.40`, `BE = 97.4 bp/s`, delay-tolerant), it **fails synchronized circular & 7d-block permutation nulls (`p_circR = 0.186`, `p_blkR = 0.269`, `p_circ% = 0.113`)** because `+48h` delay still yields `+12.57R` (unconditional 168h long drift on `N = 85` sparse trades). Moreover, ETH collapses (`R/DD = 0.23`, `LBTO = -10.7R`, negative in 2023/2024, `p = 0.488`) and SOL incurs `56.6% / 13.8R` MaxDD.",
        "",
        "## 6. Artifact Paths",
        "",
        f"- L1 Scan JSON: `{OUT_DIR / 'l1_scan_results.json'}`",
        f"- L1 Stage-2 Probe JSON: `{OUT_DIR / 'l1_stage2_probe.json'}`",
        f"- L2 Full Results JSON: `{OUT_DIR / 'l2_results.json'}`",
        f"- Summary JSON: `{OUT_DIR / 'summary_report.json'}`",
        f"- Full Markdown Report: `{OUT_DIR / 'W2_PA3_SWING_MR_REPORT.md'}`",
        f"- Per-Symbol L2 Trade CSVs: `{OUT_DIR}/T{{13,14}}_{{BTC,ETH,SOL}}USDT_trades.csv`",
        "",
    ]

    (OUT_DIR / "W2_PA3_SWING_MR_REPORT.md").write_text("\n".join(md_lines), encoding="utf-8")
    print(f"Wrote summary_report.json and W2_PA3_SWING_MR_REPORT.md to {OUT_DIR}")
    return summary


if __name__ == "__main__":
    generate_reports()
