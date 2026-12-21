"""Generate publication-grade JSON + Markdown final report for FAM-03 / W1-L3."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L3-FLOW")


def _fmt_table_l2(r: dict[str, Any]) -> str:
    lines = [
        "| Target | Trades | Net% (1x) | Net R | R/DD | MaxDD% | MaxDD R | WR% | Payoff | BE (bp/s) | LBTO% / R | LBWO% / R | 2022 / 2023 / 2024 Net% | Long / Short Net% | Med/Max Hold (h) | TimeInMkt% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    rows = [
        ("BTCUSDT", r["per_symbol"]["BTCUSDT"]["metrics"]),
        ("ETHUSDT", r["per_symbol"]["ETHUSDT"]["metrics"]),
        ("SOLUSDT", r["per_symbol"]["SOLUSDT"]["metrics"]),
        ("**PORT_3MAJ (eqw)**", r["portfolio_3majors_eqw"]),
        ("PORT_BTC_ETH (eqw)", r["portfolio_btc_eth_eqw"]),
    ]
    for name, m in rows:
        by = m["by_year"]
        ls = m["long_vs_short"]
        rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "n/a"
        pay = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "n/a"
        be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "n/a"
        yr_s = f"{by['2022']['net_pct']:+.1f}% / {by['2023']['net_pct']:+.1f}% / {by['2024']['net_pct']:+.1f}%"
        ls_s = f"{ls['long']['net_pct']:+.1f}% / {ls['short']['net_pct']:+.1f}%"
        lbto_s = f"{m['LBTO']['net_pct']:+.1f}% / {m['LBTO']['net_R']:+.1f}R"
        lbwo_s = f"{m['LBWO']['net_pct']:+.1f}% / {m['LBWO']['net_R']:+.1f}R"
        hold_s = f"{m['median_hold_h']:.0f} / {m['max_hold_h']:.0f}"
        lines.append(
            f"| {name} | {m['trades']} | {m['net_pct']:+.2f}% | {m['net_R']:+.2f} | {rdd} | "
            f"{m['max_dd_pct']:.2f}% | {m['max_dd_R']:.2f} | {m['win_rate_pct']:.1f}% | {pay} | "
            f"{be} | {lbto_s} | {lbwo_s} | {yr_s} | {ls_s} | {hold_s} | {m['time_in_mkt_pct']:.1f}% |"
        )
    return "\n".join(lines)


def build_report() -> None:
    l1 = json.loads((EVIDENCE_DIR / "l1_scan_results.json").read_text(encoding="utf-8"))
    l2 = json.loads((EVIDENCE_DIR / "l2_results.json").read_text(encoding="utf-8"))
    diag = json.loads((EVIDENCE_DIR / "l2_attribution_diag.json").read_text(encoding="utf-8"))

    # Build L1 family summary table (4h bars, 72h horizon, averaged across BTC/ETH/SOL)
    df_l1 = pd.DataFrame(l1["results"])
    sub4_72 = df_l1[(df_l1["bar_hours"] == 4) & (df_l1["horizon_h"] == 72)].copy()
    l1_summary_rows = []
    key_sigs = [
        ("H2_abs_spot_72h", "H2: Spot Passive Absorption z(ret_72h)-z(ncvd_spot_72h)"),
        ("H6_perp_cvd_z_72h", "H6: Pure Perp CVD z(ncvd_perp_72h)"),
        ("H1_cvd_zdiff_72h", "H1: Spot-minus-Perp CVD z(spot)-z(perp) [NOTE: inverted sign!]"),
        ("H4_whale_div_sp_72h", "H4: Spot-minus-Perp Whale CVD [NOTE: inverted sign!]"),
        ("H4_whale_flow_p_72h", "H4: Pure Perp Whale-Weighted CVD"),
        ("H2_abs_perp_72h", "H2: Perp Price-vs-CVD Absorption z(ret_72h)-z(ncvd_perp_72h)"),
        ("H3_spot_trend_72h", "H3: Spot-Dominated Trend Conditioning"),
        ("H3_frenzy_fade_72h", "H3: Perp-Share Frenzy Exhaustion Fade"),
        ("H6_spot_cvd_z_72h", "H6: Pure Spot CVD z(ncvd_spot_72h)"),
    ]
    l1_md_lines = [
        "| Signal | Mechanism | BTC 72h L/S (t_NW) | ETH 72h L/S (t_NW) | SOL 72h L/S (t_NW) | Mean L/S | 3-Yr Consistent Syms |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for sc, desc in key_sigs:
        g = sub4_72[sub4_72["signal"] == sc].set_index("symbol")
        if len(g) < 3:
            continue
        vals = {}
        for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
            vals[s] = f"{g.loc[s, 'ls_bps']:+.0f}bp ({g.loc[s, 't_ls_nw']:+.2f})"
        mean_ls = float(g["ls_bps"].mean())
        n_cons = int(g["ls_yr_consistent"].sum())
        l1_md_lines.append(
            f"| `{sc}` | {desc} | {vals['BTCUSDT']} | {vals['ETHUSDT']} | {vals['SOLUSDT']} | {mean_ls:+.1f}bp | {n_cons}/3 |"
        )
        l1_summary_rows.append({
            "signal": sc,
            "mechanism": desc,
            "mean_ls_bps_72h": round(mean_ls, 2),
            "n_yr_consistent_syms": n_cons,
            "per_symbol": {
                s: {
                    "ls_bps": float(g.loc[s, "ls_bps"]),
                    "t_ls_nw": float(g.loc[s, "t_ls_nw"]),
                    "ic": float(g.loc[s, "ic"]),
                    "yr_consistent": bool(g.loc[s, "ls_yr_consistent"]),
                }
                for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
            },
        })

    # Falsification summary table for T05 and T06
    def _falsif_table(tr: dict[str, Any], joint_perm: dict[str, Any] | None = None) -> str:
        pf = tr["portfolio_3majors_falsification"]
        base = tr["portfolio_3majors_eqw"]
        lines = [
            "| Probe (PORT_3MAJ eqw) | Trades | Net% (1x) | Net R | R/DD | BE (bp/s) | Notes |",
            "|---|---:|---:|---:|---:|---:|---|",
            f"| **Baseline (+0 bar)** | {base['trades']} | {base['net_pct']:+.2f}% | {base['net_R']:+.2f} | {base['R_over_DD']:.2f} | {base['breakeven_bp_per_side']:.1f} | k+1 open fill, 10bp/s + exact funding |",
        ]
        for k, note in [
            ("delay_+1bar(4h)", "4h execution lag"),
            ("delay_+3bar(12h)", "12h execution lag"),
            ("delay_+12bar(48h)", "48h execution lag (causal decay check)"),
            ("inversion", "Flipped signal sign"),
            ("adverse_funding_2x", "2x penalty on all funding payments"),
        ]:
            v = pf[k]
            rdd = f"{v['R_over_DD']:.2f}" if v["R_over_DD"] is not None else "n/a"
            be = f"{v['be_bp']:.1f}" if v["be_bp"] is not None else "n/a"
            lines.append(
                f"| `{k}` | {v['trades']} | {v['net_pct']:+.2f}% | {v['net_R']:+.2f} | {rdd} | {be} | {note} |"
            )
        if joint_perm is not None:
            lines.append(
                f"| `circular_perm (n={joint_perm['n_perm']})` | — | obs {joint_perm['net_pct_obs']:+.2f}% (p={joint_perm['net_pct_p']:.4f}) | obs {joint_perm['net_R_obs']:+.2f} (p={joint_perm['net_R_p']:.4f}) | z={joint_perm['net_R_z']:+.2f} | — | Synchronized 3-major circular shift |"
            )
        return "\n".join(lines)

    # 2x2 Ablation table
    ab_lines = [
        "| Spec (Diagnostic Attribution, 2022–2024) | PORT_3MAJ Trades | Net% | Net R | R/DD | MaxDD% | BE (bp/s) | 2022 / 2023 / 2024 Net% | SOL Net% (R/DD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, lbl in [
        ("T05_abs_gated", "**T05 (Frozen)**: Spot Absorption + `perp_share_z < 0`"),
        ("D1_abs_ungated", "Diag D1: Spot Absorption (ungated)"),
        ("D2_mom_gated", "Diag D2 (Placebo): Raw `z(ret_72h)` + `perp_share_z < 0`"),
        ("D3_mom_ungated", "Diag D3 (Baseline): Raw `z(ret_72h)` (ungated)"),
    ]:
        pm = diag["ablation"][key]["PORT_3MAJ"]
        sm_sol = diag["ablation"][key]["per_symbol"]["SOLUSDT"]
        by = pm["by_year"]
        ab_lines.append(
            f"| {lbl} | {pm['trades']} | {pm['net_pct']*100:+.2f}% | {pm['net_R']:+.2f} | "
            f"{pm['R_over_DD']:.2f} | {pm['max_dd_pct']*100:.2f}% | {pm['breakeven_bp_per_side']:.1f} | "
            f"{by['2022']['net_pct']*100:+.1f}% / {by['2023']['net_pct']*100:+.1f}% / {by['2024']['net_pct']*100:+.1f}% | "
            f"{sm_sol['net_pct']*100:+.1f}% ({sm_sol['R_over_DD']:.2f}) |"
        )

    t05 = l2["T05"]
    t06 = l2["T06"]
    jp = diag["t05_joint_portfolio_permutation"]

    md = f"""# FAM-03 / W1-L3-MAJORS-PERP-SPOT-FLOW — Research & Falsification Report

**Disposition:** **SURVIVE (Conditional — T05 SURVIVES; T06 KILLED)**  
**Lane:** `FAM-03 / W1-L3-MAJORS-PERP-SPOT-FLOW` (BTCUSDT, ETHUSDT, SOLUSDT)  
**Data Tier:** `discovery` ONLY (`2021-12-01` to `2024-12-31`; `2021-12` strict warmup, `2022–2024` evaluation; ZERO access to selection/internal_audit/holdout)  
**Reserved L2 Trials Used:** `T05`, `T06` (2 of 2 used; 0 refunded)  
**Harness:** `quant_research.step4.lanes.common.eval_harness` (k+1 open fill >= `decision_ms`, 10 bp/side adverse Taker, exact `mark_klines`-joined settled funding, <=504h hold cap, zero compounding)

---

## 1. Executive Summary & Disposition

| Trial | Mechanism | Disposition | PORT_3MAJ Net% (1x) | Net R | R/DD | MaxDD% | BE (bp/s) | 22/23/24 Net% | Joint Perm p (Net R) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| **T05** | `SPOT_ABSORB_REGIME_72H`: `z_30d(ret_72h) - z_30d(ncvd_spot_72h)` gated by `perp_share_z_72h < 0` (4h, 72h hold/flip) | **SURVIVE** | **+88.48%** | **+32.34** | **8.51** | **12.07%** | **76.4** | +58.8 / +21.9 / +7.8 | **0.0050** (z=+3.63) |
| **T06** | `WHALE_PERP_SPOT_DIV_72H`: `whale_flow_perp_72h - whale_flow_spot_72h` (zero price return, 4h, 72h hold/flip) | **KILL** | +40.93% | +26.47 | 3.33 | 33.28% | 23.8 | +0.4 / +47.9 / -6.0 | BTC zero-fee artifact + SOL fail + 2024 decay |

### Core Scientific Discovery (Falsifying the Naive Prior)
1. **Naive textbook hypothesis (`spot_CVD > perp_CVD` = bullish) FAILS with the OPPOSITE sign on Binance majors.** Across BTC, ETH, and SOL, aggressive spot *taker* buying relative to price or perp flow is consistently **bearish**, not bullish.
2. **True Binance microstructure physics = Spot Passive Limit-Order Absorption (`H2_abs_spot_72h = z_30d(ret_72h) - z_30d(ncvd_spot_72h)`):** When price advances (`z_ret > 0`) *despite* heavy net spot taker selling (`z_ncvd_spot < 0`), passive institutional limit bids on Binance Spot are absorbing retail/panic spot market sells (bullish). Conversely, heavy spot taker buying that fails to lift price signals overhead limit-ask distribution (bearish).
3. **Spot-Liquidity Regime Conditioning (`H3_perp_share_z_72h < 0`):** L1 showed that Spot Passive Absorption carries strong edge when Binance Spot commands an above-average share of combined perp+spot quote volume (BTC `+185bp t=2.61`, ETH `+177bp t=2.41`, SOL `+214bp t=2.05`), whereas it decays to noise on BTC (`+51bp t=0.84`) and SOL (`+72bp t=0.80`) during perp-dominated leverage regimes.
4. **Honest Attribution & Nuance:** A 2x2 diagnostic ablation shows Spot Passive Absorption genuinely outperforms raw 72h price momentum (`R/DD 8.51 vs 6.17` gated, `10.18 vs 5.59` ungated; `MDD 12.07% vs 20.05%`; SOL `+130.7% R/DD 3.60` vs `+29.8% R/DD 1.05`). However, T05 still has moderate weekly return correlation with 72h momentum (`0.623` on `PORT_3MAJ`, `0.346` on ETH), and the `perp_share_z < 0` gate attenuated 2024 PnL (`+7.8%` gated with BTC `-2.5%`, ETH `-6.2%`, SOL `+32.2%`, vs `+46.3%` ungated in diagnostic D1).

---

## 2. Data Audit & Causal Hard-Physics Verification

- **Exclusively Discovery Tier:** Loaded via `quant_research.step4.dev_loader` (`tier='discovery'`, `2021-12-01`..`2024-12-31`) inside `tier1_light_slot(requested_workers=2)` + `pinned_thread_env(1)`.
- **Causal Violation Caught & Masked:** Raw `SOLUSDT` spot 5m klines contain **1 delayed bar** (`open_ms=1640321700000`, 2021-12-24) with `available_ms = close_ms + 476ms > perp.available_ms`. Our loader strictly masks any spot/mark bar with `available_ms > decision_ms` to `NaN` (never peeking, never double-counting volume) and asserts `feature.available_ms <= decision_ms` on 100% of joined rows.
- **Volume Identity:** `max |volume - (taker_buy_volume + taker_sell_volume)| <= 4.7e-10` across all perp & spot bars.
- **Funding Ledger:** Joined strictly via `eval_harness.FundingLedger.from_frames(funding, mark_klines_5m)` (`0` stale mark joins on BTC/ETH; SOL preserves variable cadence: `3355` 8h, `99` 2h, `2` 4h settlements).
- **Binance BTCUSDT Zero-Fee Promo Audit (`2022-07-08`..`2023-03-22`):** Mean BTC perp quote-volume share shifted from `0.7725` (2022) to `0.8798` (2024), confirming why 30-day rolling z-scores are mandatory and why every BTC L2 trial was audited separately inside vs outside the zero-fee window.

---

## 3. L1 Scientific Scan (0 L2 Trials — 1,620 Evaluations)

Tested 6 distinct sub-hypothesis families (H1–H6) across BTCUSDT, ETHUSDT, SOLUSDT on 1h & 4h bars and causal executable forward horizons (4h, 12h, 24h, 72h, 168h; entry at `k+1 open >= decision_ms`).

{chr(10).join(l1_md_lines)}

**L1 Key Takeaways:**
- **4h bars matched or beat 1h bars** across every surviving mechanism while slashing noise and turnover.
- **H2 (`H2_abs_spot_72h`)** was the ONLY mechanism positive across all 3 majors AND all 3 years (`2022/2023/2024`) with gross spreads of `+127bp` to `+161bp` at 72h (6x–8x the 20bp RT cost).
- **H1 (`H1_cvd_zdiff_72h`) & H4 (`H4_whale_div_sp_72h`)** showed the *inverted* sign (`perp > spot` bullish on BTC & ETH, flat on SOL), with very low correlation (`0.13..0.22`) to 72h price returns.
- **H3 standalone directional fade (`H3_frenzy_fade`)** was dead at L1 (`<10bp`), whereas **H3 as a spot-dominance regime gate (`perp_share_z_72h < 0`)** lifted `H2_abs_spot_72h` L1 72h spread on all 3 symbols (`BTC +129 -> +185bp`, `ETH +160 -> +177bp`, `SOL +151 -> +214bp`).

---

## 4. L2 Execution Results (Frozen Trials T05 & T06)

### Trial T05 — `SPOT_ABSORB_REGIME_72H` (**SURVIVE**)
- **Frozen Spec:** 4h bars; `abs_spot = z_30d(ret_72h) - z_30d(ncvd_spot_72h)`; entry `+1` if `abs_spot >= 1.5` and `perp_share_z_72h < 0`, `-1` if `abs_spot <= -1.5` and `perp_share_z_72h < 0`; hold 72h (18 bars) or flip on opposite signal; 10 bp/side adverse Taker + exact mark-joined funding; zero compounding.

{_fmt_table_l2(t05)}

#### T05 Falsification & Robustness Audit
{_falsif_table(t05, jp)}

- **Per-Symbol Circular-Shift Permutation (`n=200`, `block=18` bars):**
  - BTCUSDT: `net_R p = 0.0199 (z=+2.43)`, `net_pct p = 0.0498 (z=+1.91)`
  - ETHUSDT: `net_R p = 0.0398 (z=+2.02)`, `net_pct p = 0.0697 (z=+1.64)`
  - SOLUSDT: `net_R p = 0.0249 (z=+1.91)`, `net_pct p = 0.0299 (z=+1.73)`
- **BTC Zero-Fee Promo Split:** Inside zero-fee (`16` trades): `+47.79% (+23.16 R)`; **Outside zero-fee (`39` trades): `+21.41% (+15.70 R)`** — survives cleanly outside the promo window.
- **Delay Monotonicity:** Clean causal decay `+88.5% (+0) -> +86.3% (+4h) -> +56.2% (+12h) -> +7.8% (+48h)`.
- **Funding Stress:** 2x adverse funding reduces portfolio Net% from `+88.48%` to `+79.94%` (`R/DD 8.51 -> 7.77`).

---

### Trial T06 — `WHALE_PERP_SPOT_DIV_72H` (**KILL**)
- **Frozen Spec:** 4h bars; pure flow `whale_flow_perp_72h - whale_flow_spot_72h` (ZERO price-return input), `|z| >= 1.5`, 72h hold/flip.

{_fmt_table_l2(t06)}

#### T06 Falsification & Why It Is KILLED
{_falsif_table(t06, None)}

**Kill Evidence:**
1. **BTC Zero-Fee Artifact:** Inside zero-fee (`32` trades): `+59.37% (+33.27 R)`; **Outside zero-fee (`101` trades): `-3.01% (+10.96 R)`** — entire 1x notional BTC profit was a 2022–2023 zero-fee promo artifact.
2. **2024 Collapse on Majors:** BTC `-18.8%`, ETH `-12.6%`, `PORT_BTC_ETH -15.7%`, `PORT_3MAJ -6.0%`.
3. **SOL Failure:** `-9.00%`, `BE = 7.5 bp/s (<10bp cost)`, permutation `p = 0.398`.
4. **Non-Monotonic Delay Profile:** `+4h` delay (`+42.28%`) exceeded `+0` (`+40.93%`), and `+48h` delay (`+32.69%`) barely decayed — symptomatic of noisy low-frequency drift rather than crisp flow timing.

---

## 5. Mechanism-Attribution Diagnostic (2x2 Ablation — NOT Extra L2 Trials)

To verify that T05 is genuine spot-microstructure absorption rather than disguised 72h price momentum, we decomposed T05 against raw `z_30d(ret_72h)` with and without the `perp_share_z_72h < 0` gate:

{chr(10).join(ab_lines)}

- **Weekly Net R Correlation (T05 vs Ungated 72h Momentum):** `PORT_3MAJ = 0.623` (`BTC 0.483`, `ETH 0.346`, `SOL 0.619`).
- **Key Scientific Findings:**
  1. Subtracting `z(ncvd_spot_72h)` from `z(ret_72h)` cuts MaxDD by 36%–40%, lifts portfolio `R/DD` by +38% (gated: `6.17 -> 8.51`) to +82% (ungated: `5.59 -> 10.18`), and rescues SOL from marginal momentum (`R/DD 1.05`, `2024 -26.8%`) to a high-edge alpha (`R/DD 3.60`, `2024 +32.2%`, `BE 96.0 bp/s`).
  2. **Wave-2 Note:** While our frozen T05 (`perp_share_z < 0` gated) achieved the lowest MaxDD (`12.07%`) and highest BE (`76.4 bp/s`), the diagnostic ungated variant (`D1`) had higher 2024 persistence (`+46.3%` vs `+7.8%`) and `R/DD = 10.18` with one fewer parameter. We DO NOT retroactively substitute `D1` for `T05` in Wave 1; we flag this transparently for potential Wave-2 pre-registration.

---

## 6. Artifact & Code Paths

- Lane Code:
  - `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l3_flow/data_prep.py`
  - `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l3_flow/l1_scan.py`
  - `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l3_flow/l2_eval.py`
  - `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l3_flow/build_report.py`
- Evidence Artifacts (`/root/workspace/quant/evidence/PKG-STEP4-W1-L3-FLOW/`):
  - `REPORT.md` (this report)
  - `final_report.json` (consolidated structured JSON)
  - `l1_scan_results.json` (1,620 L1 evaluations + regime diagnostics)
  - `l2_results.json` (full T05, T06, placebo metrics & falsification)
  - `l2_attribution_diag.json` (2x2 ablation, correlations, joint portfolio permutation)
"""

    (EVIDENCE_DIR / "REPORT.md").write_text(md, encoding="utf-8")

    final_json = {
        "lane": "FAM-03 / W1-L3-MAJORS-PERP-SPOT-FLOW",
        "disposition": "SURVIVE",
        "trial_dispositions": {"T05": "SURVIVE", "T06": "KILL"},
        "trials_used": ["T05", "T06"],
        "trials_refunded": [],
        "data_audits": [a for a in l1["audits"] if a["bar_hours"] == 1],
        "regime_diag": l1["regime_diag"],
        "funding_audit": l2["funding_audit"],
        "l1_summary_4h_72h": l1_summary_rows,
        "T05": t05,
        "T06": t06,
        "attribution_diag": diag,
    }
    (EVIDENCE_DIR / "final_report.json").write_text(json.dumps(final_json, indent=2), encoding="utf-8")
    print("Wrote REPORT.md and final_report.json successfully.")


if __name__ == "__main__":
    build_report()
