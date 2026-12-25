"""Generate consolidated JSON + Markdown evidence report for FAM-01 / W1-L1-BASIS."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.lanes.common.eval_harness import compute_trade_metrics

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L1-BASIS")
SPAN_MS = int(
    (pd.Timestamp("2025-01-01T00:00:00Z") - pd.Timestamp("2022-01-01T00:00:00Z")).total_seconds()
    * 1000
)


def _portfolio_subset(trial_id: str, symbols: tuple[str, ...]) -> dict[str, Any]:
    w = 1.0 / len(symbols)
    frames = []
    tim_sum = 0.0
    for sym in symbols:
        t = pd.read_csv(OUT_DIR / f"{trial_id}_{sym}_trades.csv")
        tim_sum += float((t["exit_ms"] - t["entry_ms"]).sum()) / SPAN_MS
        for col in (
            "gross_price_pct", "funding_pct", "gross_pct", "cost_pct", "net_pct", "gross_R", "net_R"
        ):
            t[col] = t[col] * w
        frames.append(t)
    comb = pd.concat(frames, ignore_index=True)
    m = compute_trade_metrics(comb, total_span_ms=SPAN_MS, leg_weight_total=w)
    m["time_in_mkt_pct"] = min(1.0, tim_sum / len(symbols))
    return m


def main() -> None:
    l2 = json.loads((OUT_DIR / "l2_results.json").read_text(encoding="utf-8"))
    l1_df = pd.read_csv(OUT_DIR / "l1_scan_full.csv")
    baselines = json.loads((OUT_DIR / "l1_baselines.json").read_text(encoding="utf-8"))

    # Fix portfolio avg TiM in l2 json + add BTC+ETH 50/50 attribution (read-only decomposition of T01/T02)
    for tid in ("T01", "T02"):
        l2[tid]["portfolio_eqw_3majors"] = _portfolio_subset(tid, ("BTCUSDT", "ETHUSDT", "SOLUSDT"))
        l2[tid]["attribution_btc_eth_50_50"] = _portfolio_subset(tid, ("BTCUSDT", "ETHUSDT"))

    # Overlap between T01 and T02 trades
    overlap: dict[str, Any] = {}
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        t1 = pd.read_csv(OUT_DIR / f"T01_{sym}_trades.csv")
        t2 = pd.read_csv(OUT_DIR / f"T02_{sym}_trades.csv")
        ov = sum(
            1 for _, r2 in t2.iterrows()
            if ((t1["entry_ms"] < r2["exit_ms"]) & (t1["exit_ms"] > r2["entry_ms"])).any()
        )
        overlap[sym] = {
            "T01_trades": len(t1),
            "T02_trades": len(t2),
            "T02_overlapping_T01": ov,
            "T02_overlap_pct": round(100.0 * ov / len(t2), 1) if len(t2) else 0.0,
        }

    # Build L1 family summary
    l1_1h = l1_df[(l1_df["frame"] == "1h") & (l1_df["n_episodes"] >= 15)].copy()
    l1_1h["abs_t"] = l1_1h["t_nw"].abs()
    top_by_fam = (
        l1_1h.sort_values("abs_t", ascending=False)
        .groupby(["family", "symbol"], as_index=False)
        .first()
        .drop(columns=["abs_t"])
        .to_dict(orient="records")
    )

    summary = {
        "lane": "FAM-01 / W1-L1-MAJORS-FUNDING-BASIS",
        "disposition": "SURVIVE_ASSET_SPECIFIC",
        "disposition_detail": (
            "SURVIVE on ETHUSDT & BTCUSDT (T01 primary ETH survivor p_circ=0.007, T02 primary BTC survivor "
            "R/DD=7.07 p_blk=0.030; BTC+ETH 50/50 strong 3/3 years on both). KILL on SOLUSDT for both "
            "unfiltered T01 (-8.6R) and T02 (-18.6R) due to falling-knife liquidation cascades."
        ),
        "trials_reserved": ["T01", "T02"],
        "trials_used": ["T01", "T02"],
        "trials_refunded": [],
        "tier": "discovery (2021-12 warm-up; evaluated 2022-01-01..2024-12-31)",
        "harness": "quant_research.step4.lanes.common.eval_harness (k+1 open, 10bp/s Taker, mark_klines funding, no compounding)",
        "l1_baselines_1h": baselines["1h"],
        "l1_best_by_family_symbol": top_by_fam,
        "l2_trials": l2,
        "t01_vs_t02_overlap": overlap,
    }
    (OUT_DIR / "FAM01_W1_L1_BASIS_SUMMARY.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    (OUT_DIR / "l2_results.json").write_text(json.dumps(l2, indent=2), encoding="utf-8")

    def _row(label: str, m: dict[str, Any], f: dict[str, Any] | None = None) -> str:
        by = m["by_year"]
        yr_r = "/".join(f"{by[str(y)]['net_R']:+.1f}" for y in (2022, 2023, 2024))
        yr_p = "/".join(f"{by[str(y)]['net_pct']*100:+.1f}%" for y in (2022, 2023, 2024))
        rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "N/A"
        pr = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "N/A"
        be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "N/A"
        if f is not None:
            d1 = f["delay_sweep"]["+1h"]["net_R"]
            d3 = f["delay_sweep"]["+3h"]["net_R"]
            d12 = f["delay_sweep"]["+12h"]["net_R"]
            inv = f["inversion"]["net_R"]
            f2x = f["adverse_funding_2x"]["net_R"]
            pc = f["perm_circular_net_R"]["p_value"]
            pb = f["perm_block168_net_R"]["p_value"]
            f_str = f"| {d1:+.1f}/{d3:+.1f}/{d12:+.1f} | {inv:+.1f}R | {f2x:+.1f}R | {pc:.3f}/{pb:.3f} |"
        else:
            f_str = "| — | — | — | — |"
        return (
            f"| {label} | {m['trades']} | {m['net_pct']*100:+.1f}% | {m['net_R']:+.2f}R | "
            f"{rdd} | {m['max_dd_pct']*100:.1f}%/{m['max_dd_R']:.1f}R | {m['win_rate']*100:.1f}% | "
            f"{pr} | {be} | {m['LBTO']['net_R']:+.1f}/{m['LBWO']['net_R']:+.1f}R | "
            f"{yr_r} ({yr_p}) | {m['median_hold_h']:.0f}/{m['max_hold_h']:.0f}h ({m['time_in_mkt_pct']*100:.1f}%) "
            f"{f_str}"
        )

    t1 = l2["T01"]
    t2 = l2["T02"]

    md = f"""# FAM-01 / W1-L1 Majors Funding & Basis — Discovery Report

## 1. Executive Disposition & Trial Accounting
- **Disposition**: **SURVIVE (Asset-Specific: ETHUSDT & BTCUSDT; SOLUSDT KILLED on unfiltered rules)**
- **Reserved / Used / Refunded Trials**: Reserved `T01, T02` | Used `T01, T02` | Refunded `none`
- **Data Tier & Physics**: Strictly `tier='discovery'` (`2021-12` causal warm-up; evaluated `2022-01-01`..`2024-12-31`), zero access to selection/internal_audit/holdout. All joins verified `feature.available_ms <= decision_ms` (including a 1-row +476ms spot kline latency anomaly on SOLUSDT in Dec 2021 handled causally via backward `merge_asof`). Funding cashflows computed via `eval-common` `FundingLedger` joining 5m `mark_klines` (since `funding.mark_price` is 100% null) and preserving SOL's 2h/4h/8h cadence shifts. Execution at `k+1` bar open, 10 bp/side adverse Taker cost (20 bp RT), fixed 1x unlevered notional & 1R vol-normalized (zero compounding), max hold <= 504h.

## 2. L1 Exploratory Scan Summary (0 L2 Trials; 1h & 4h Bars across 6 Sub-Hypotheses)

### Unconditional Buy-and-Hold Baselines (Discovery 2022–2024, 1h LONG Total Return = Price + Funding, bp)
| Symbol | 4h | 12h | 24h | 72h (22/23/24) | 168h (22/23/24) |
|---|---:|---:|---:|---:|---:|
| BTCUSDT | +1.3 | +4.0 | +8.1 | +24.8 (-72/+83/+64) | +62.6 (-160/+194/+156) |
| ETHUSDT | +0.5 | +1.6 | +3.3 | +10.2 (-62/+55/+38) | +28.6 (-130/+121/+96) |
| SOLUSDT | +3.1 | +9.1 | +18.6 | +53.4 (-135/+230/+65) | +129.9 (-284/+513/+161) |

### Hypothesis-by-Hypothesis L1 Verdict
1. **H1 — Spot-Perp / Premium Basis Dislocation**:
   - **BTCUSDT LONG extreme discount**: `H1a_prem_z168 < -2` (24h: +103.6bp, t_nw=+3.17, 3/3 yrs: +223/+81/+85bp) and `H1b_prem_z720 < -2` (72h: +176.6bp, t_nw=+3.09, 3/3 yrs: +133/+220/+179bp).
   - **ETH/SOL blind discount catching fails in bear markets**: `H1a_prem_z168 < -2` loses -409bp (72h) on ETH in 2022 and -126bp (24h) on SOL in 2022 because buying *during* ongoing basis collapse catches liquidation knives.
   - **Short-side positive basis fade is weak/fragile**: `ETH H1a_prem_z168 > +2 SHORT` shows +51.0bp at 24h (t_nw=+1.98, 3/3 yrs: +108/+46/+32bp) but vanishes at 72–168h; BTC `H1b > +2 SHORT` barely clears 20bp (+23.4bp at 12h, only +3.7bp in 2024).
2. **H2 — Premium Velocity, Acceleration & Washout Inflection (PRIMARY SURVIVOR)**:
   - **H2c Basis Washout Inflection (`min_24h(prem_z_168) < -1.8 AND d_prem_4h_z > +0.8 -> LONG`)** solves the falling-knife problem across all 3 majors in L1:
     - BTC 168h: **+243.6bp** (excess +181.0bp, **t_nw=+4.15**, 114 episodes, 3/3 yrs: +61/+412/+230bp).
     - ETH 168h: **+294.8bp** (excess +266.2bp, **t_nw=+3.08**, 99 episodes, 3/3 yrs: +159/+370/+455bp).
     - SOL 168h: **+273.7bp** (1h) / **+344.1bp** (4h, t_nw=+1.75, 118 episodes, 3/3 yrs: +121/+734/+144bp).
   - **CRITICAL ORTHOGONALITY DISCOVERY (Not Price Dip-Buying!)**:
     - Jaccard overlap between `H2c` and a pure price-return inflection (`min_24h(ret24_z) < -1.8 & ret4_z > +0.8`) is only **3.3%–5.5%**.
     - Conditioning `H2c` on **NO major price crash** (`min_24h(ret24_z) >= -1.5`, i.e., **Spot-Absorbed Basis Dislocation** where perp shorts panicked while spot held price up) dramatically amplifies alpha across all 3 majors:
       - BTC 72h: **+154.3bp (t_nw=+3.63, 3/3 yrs: +152/+107/+207)** (vs price-inflect only +19.8bp, t=+0.44).
       - ETH 168h: **+414.7bp (t_nw=+4.91, 3/3 yrs: +427/+161/+572)**.
       - SOL 168h: **+726.8bp (t_nw=+3.82, 3/3 yrs: +306/+1174/+319)** vs **-73.0bp** when `H2c` coincided with an actual price crash!
   - **Shorting positive basis spikes (`H2a/H2b SHORT`) is a NEGATIVE EDGE (bull momentum)**: ETH `H2a` 168h = -122.6bp (t=-2.56, 3/3 yrs negative), SOL `H2b` 24h = -101.0bp (t=-2.90, 3/3 yrs negative).
3. **H3 — Funding-Rate Extremes & Persistence (SECONDARY SURVIVOR ON BTC/ETH)**:
   - **Shorting extreme positive funding is a MASSIVE TRAP**: BTC `H3d_cumfr24_z720 > +2 SHORT` loses **-323.4bp** at 168h (t=-2.46); collecting +41.3bp funding carry is obliterated by -364.7bp price rallies.
   - **LONG 30d negative funding washout (`H3d_cumfr24_z720 < -2.0`)**: Only 6.9–13.9% bar-level Jaccard overlap with `H2c`. Even strictly disjoint (`H3d & ~H2c`), delivers 3/3 year-consistent positive 72h returns on BTC (+108.5bp, t=+2.43), ETH (+172.3bp, t=+1.35), and SOL (+56.1bp; 168h +269.7bp).
4. **H4 — Funding-vs-Basis Divergence**:
   - Raw thresholds (`implied_fr - last_fr > +1.5bp`) are regime-skewed (only 14–22 bars in quiet 2023 on BTC/ETH; negative in 2023 on BTC/ETH). On SOL 4h 72h, shows +378.4bp (t=+2.51, 3/3 yrs) but driven by extreme funding volatility episodes already captured in H2/H3.
5. **H5 — Settlement-Cycle Convexity (KILLED)**:
   - Pre-settlement negative funding (`H5a`) barely triggers in 2023–2024 on BTC/ETH (2–7 bars in 2024). Post-settlement snapbacks (`H5c/H5d`) fail to clear 20bp RT across years.
6. **H6 — SOL 2/4/8h Cadence & Relative Basis vs BTC (KILLED / DIAGNOSTIC)**:
   - SOL `interval_hours < 8` occurred in **exactly 1 episode**: 2022-11-09 to 2022-11-18 (FTX collapse, 101 settlements, 211h). Going LONG earned +250.8bp funding over 24h (flat price +4.3bp), then lost **-594bp/-885bp price** over 72h/168h (net -172bp/-303bp despite +423bp/+581bp funding carry). Funding carry during insolvency cascades is a widowmaker.
   - Relative basis vs BTC (`H6a/H6b`) did not beat direct single-asset basis/funding signals.

## 3. L2 Execution & Falsification Results (T01 & T02 via `eval-common` Harness)

Both trials are **LONG-only with dynamic CASH abstention** (`short` trades = 0), strictly non-compounded, fixed 1x notional & vol-normalized 1R, `k+1` open fill, 10 bp/side Taker, exact `mark_klines` funding.

### Master L2 Performance & Falsification Table (Discovery 2022–2024)
| Trial / Asset | N | Net % | Net R | R/DD | MaxDD (%/R) | WR | PR | BE (bp/s) | LBTO/LBWO (R) | By-Year R (22/23/24) | Hold (med/max, TiM) | Delay +1/+3/+12h (R) | Inv (R) | 2×AdvF (R) | Perm p (circ/blk168) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
{_row("T01 EQW-3MAJ", t1["portfolio_eqw_3majors"])}
{_row("T01 BTC+ETH*", t1["attribution_btc_eth_50_50"])}
{_row("T01 BTCUSDT", t1["per_symbol"]["BTCUSDT"]["metrics"], t1["per_symbol"]["BTCUSDT"]["falsification"])}
{_row("T01 ETHUSDT", t1["per_symbol"]["ETHUSDT"]["metrics"], t1["per_symbol"]["ETHUSDT"]["falsification"])}
{_row("T01 SOLUSDT", t1["per_symbol"]["SOLUSDT"]["metrics"], t1["per_symbol"]["SOLUSDT"]["falsification"])}
{_row("T02 EQW-3MAJ", t2["portfolio_eqw_3majors"])}
{_row("T02 BTC+ETH*", t2["attribution_btc_eth_50_50"])}
{_row("T02 BTCUSDT", t2["per_symbol"]["BTCUSDT"]["metrics"], t2["per_symbol"]["BTCUSDT"]["falsification"])}
{_row("T02 ETHUSDT", t2["per_symbol"]["ETHUSDT"]["metrics"], t2["per_symbol"]["ETHUSDT"]["falsification"])}
{_row("T02 SOLUSDT", t2["per_symbol"]["SOLUSDT"]["metrics"], t2["per_symbol"]["SOLUSDT"]["falsification"])}

*`*BTC+ETH` is a read-only 50/50 asset-attribution decomposition of the exact T01/T02 trades (not an additional trial).*

### Funding & Cost Attribution (1x Fixed Notional, Discovery 2022–2024)
| Trial / Asset | Gross Price % | Settled Funding % | Taker Cost % | Net % | Perm p (circ `net_pct`) |
|---|---:|---:|---:|---:|---:|
| T01 BTCUSDT | +119.41% | -8.47% | 13.40% | +97.54% | 0.076 |
| T01 ETHUSDT | +211.23% | -6.49% | 11.80% | +192.94% | **0.003** |
| T01 SOLUSDT | +25.69% | +38.83% | 13.40% | +51.12% | 0.605 |
| T02 BTCUSDT | +83.70% | -1.21% | 10.80% | +71.68% | 0.056 |
| T02 ETHUSDT | +76.44% | +0.57% | 9.40% | +67.61% | **0.033** |
| T02 SOLUSDT | -91.42% | +23.82% | 10.60% | -78.20% | 0.934 |

### T01 vs T02 Trade-Window Overlap
- **BTCUSDT**: 41/54 (75.9%) of T02 trades overlap in time with T01 trades.
- **ETHUSDT**: 32/47 (68.1%) of T02 trades overlap in time with T01 trades.
- **Interpretation**: Both mechanisms harvest the same underlying BTC/ETH leveraged-short washout edge. **T01** captures broader 7d post-inflection squeezes (ETH primary standout: +61.7R, BE 173.5bp/s, p=0.007, 3/3 yrs strongly positive); **T02** provides a tighter, much lower-exposure (13–15% TiM) high-efficiency entry (BTC standout: R/DD=7.07, MaxDD 4.5R, p_blk=0.030).

## 4. Key Scientific Takeaways & Wave-2 Recommendations
1. **Promote to Selection (BTC/ETH only, NOT SOL)**:
   - **T01 (`FAM01_T01_BASIS_WASHOUT_INFLECTION`)** on **ETHUSDT** (primary survivor: +192.9% / +61.74R, R/DD=3.19, BE=173.5bp/s, p_circ=0.007, p_blk=0.007, 3/3 yrs positive) and **BTCUSDT** (+97.5% / +46.79R, R/DD=2.91, BE=82.8bp/s, +12h delay intact).
   - **T02 (`FAM01_T02_FUNDING_Z720_WASHOUT`)** on **BTCUSDT** (R/DD=7.07, MaxDD 4.5R, BE=76.4bp/s, p_blk=0.030, TiM=14.8%) and **ETHUSDT** (+67.6% / +19.76R, 3/3 yrs positive, p_circ_pct=0.033; notably *improves* to +28.2R with +12h delay).
2. **Do NOT deploy unfiltered funding/basis mean-reversion on SOLUSDT**: Even with +23.8% to +38.8% funding carry tailwinds, SOL's extreme negative funding/basis regimes coincide with structural liquidation cascades (FTX/Luna) where price drawdowns (-91.4% in T02) overwhelm carry.
3. **Wave-2 Follow-Up Hypothesis (0 trials spent now)**: Our L1 orthogonality test revealed that **Spot-Absorbed Basis Dislocation** (`H2c` conditioned on `min_24h(ret24_z) >= -1.5`, excluding active price crashes) raised SOL L1 168h edge from +274bp (t=1.46) to **+727bp (t=3.82, 3/3 yrs)** and ETH to **+415bp (t=4.91, 3/3 yrs)**. Testing that absorption gate on SOL/ETH/BTC is the highest-EV Wave-2 experiment for FAM-01.

## 5. Artifacts
- Code: `repo/packages/quant_research/src/quant_research/step4/lanes/w1_l1_basis/{{__init__,data_panel,l1_scan,l2_eval,generate_report}}.py`
- Evidence: `/root/workspace/quant/evidence/PKG-STEP4-W1-L1-BASIS/{{FAM01_W1_L1_BASIS_REPORT.md,FAM01_W1_L1_BASIS_SUMMARY.json,l2_results.json,l1_scan_full.csv,l1_baselines.json,T01_*_trades.csv,T02_*_trades.csv}}`
"""
    (OUT_DIR / "FAM01_W1_L1_BASIS_REPORT.md").write_text(md, encoding="utf-8")
    print("Generated FAM01_W1_L1_BASIS_REPORT.md and FAM01_W1_L1_BASIS_SUMMARY.json")


if __name__ == "__main__":
    main()
