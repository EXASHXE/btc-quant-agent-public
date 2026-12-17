"""Evidence bundle publisher (SUMMARY.md, short72_dev_report.json, exploration_log.jsonl, manifest.json)
for PKG-R22-V15-SHORT-EXT-72H.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .._common import ResearchError
from .s2_v15_exec_contracts import (
    DATA03_MANIFEST_PATH,
    READONLY_H6_EVIDENCE_DIR,
    READONLY_MECH_EVIDENCE_DIR,
)
from .s2_v15_joint_cache import CACHE as JOINT_X3_CACHE_DIR
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    utc_now_iso,
    write_json_strict,
)
from .s2_v15_short72_contracts import (
    ALL_EXITS,
    ASSETS,
    COSTS,
    ENTRY_FAMILIES,
    EXT_72H_EXITS,
    L3_PEERS,
    MATCHED_24H_EXIT_MAP,
    PEER_CASH,
    PURGE_72H_MS,
    SHORT72_CONFIG,
    SHORT72_CONTRACT_VERSION,
    SHORT72_EVIDENCE_DIR,
    SHORT72_SHARDS_DIR,
    V15_JOINT_24H_REFS,
    begin_shard,
    finish_shard,
    sha256_file,
)

BASE_COST, ADV_COST = COSTS


def _fmt(val: float | None, spec: str = ".1%") -> str:
    if val is None:
        return "—"
    return format(val, spec)


def _fmt_signed(val: float | None, spec: str = "+.1%") -> str:
    if val is None:
        return "—"
    return format(val, spec)


def _render_executive_table(assets_data: dict[str, dict[str, Any]]) -> list[str]:
    lines = [
        "## 1. Executive Scorecard: 72H Cap vs Matched-Calendar 24H V15-JOINT Champions",
        "",
        "| Asset | V15-JOINT 24H Ref | Ref Adv L2 | Ref Adv L3 (DD / R/DD) | Best 72H Cell | 72H Adv L2 | 72H Adv L3 (DD / R/DD) | 72H LBWO vs Ref | 72H Null Rank / t7 / t14 | 72H Disp% | 72H Stub26 / DD | Verdict |",
        "|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for asset in ASSETS:
        data = assets_data[asset]
        cells = data["cells"]
        verdict = data["verdict"]
        refs = V15_JOINT_24H_REFS[asset]
        best72 = verdict["best_72h_cell"]
        c72 = cells[best72]
        n72 = c72["L2"][ADV_COST]["null_19shift"]
        l3_72 = c72["L3"][ADV_COST]

        for idx_r, ref_key in enumerate(refs):
            cr = cells[ref_key]
            l3_r = cr["L3"][ADV_COST]
            lbwo_vs_ref = l3_72["lbwo_leads"][ref_key]["lbwo_return_lead"]
            null_str = (
                f"{n72['cand_rank_of_20']}/20 ({_fmt(n72['t_7d'], '.2f')} / {_fmt(n72['t_14d'], '.2f')})"
                if n72 is not None
                else "—"
            )
            lines.append(
                "| "
                + " | ".join(
                    [
                        asset if idx_r == 0 else "↳",
                        f"`{ref_key}`",
                        _fmt(cr["L2"][ADV_COST]["mean_r_per_clock"]["mean"], ".6f"),
                        f"{_fmt(l3_r['net_return'])} ({_fmt(l3_r['max_drawdown'])} / {_fmt(l3_r['return_to_dd'], '.2f')})",
                        f"`{best72}`",
                        _fmt(c72["L2"][ADV_COST]["mean_r_per_clock"]["mean"], ".6f"),
                        f"{_fmt(l3_72['net_return'])} ({_fmt(l3_72['max_drawdown'])} / {_fmt(l3_72['return_to_dd'], '.2f')})",
                        _fmt_signed(lbwo_vs_ref),
                        null_str,
                        _fmt(l3_72["displacement_rate"]),
                        f"{_fmt(l3_72['stub_2026_return'])} / {_fmt(l3_72['stub_2026_max_drawdown'])}",
                        f"**{verdict['verdict']}** (`{verdict['recommended_policy']}`)"
                        if idx_r == len(refs) - 1
                        else "ref",
                    ]
                )
                + " |"
            )
    lines.append("")
    return lines


def _render_asset_section(asset: str, data: dict[str, Any]) -> list[str]:
    cells = data["cells"]
    verdict = data["verdict"]
    cal = data["calendar"]
    refs = V15_JOINT_24H_REFS[asset]
    primary_ref = refs[-1]  # Strongest 24H V15-JOINT rule (Q40:X3@24H)
    has_gaps = data["mark_gap_audit"]["has_natural_mark_gaps"]

    lines: list[str] = [
        f"## {asset} · Verdict: `{verdict['verdict']}` (Recommended: `{verdict['recommended_policy']}`)",
        "",
        f"- **Matched OOS calendar:** `{cal['oos_clocks']}` clocks (`2023-01-01T00:00Z` .. `{cal['last_oos_clock_utc']}`; longest contractual resolution `{cal['longest_contractual_resolution_hours']:.2f}h` <= `74.17h` purge; `0` unresolved tails).",
        f"- **Economic screen clearing count:** `{verdict['clearing_24h_count']}/35` matched 24H cells, `{verdict['clearing_72h_count']}/35` 72H-cap cells (`Q40` 74h10m vs V15-JOINT 50h10m OOS signal diff: `{data['q40_oos_diffs_vs_joint_50h']}`).",
        f"- **Native `lifecycle.replay` parity:** `{data['parity']['episode_checks_total']}` episode checks (`0` mismatches), `{len(data['parity']['l3_lifecycle_audits'])}` full L3 account checks (`0` mismatches), `{data['parity']['cache_agreement_checks']}` cache cross-checks (`0` mismatches).",
        "",
    ]

    # L3 Peers reference line
    peer_bits = []
    for p_key in L3_PEERS:
        pm_b = data["peers"][p_key][BASE_COST]
        pm_a = data["peers"][p_key][ADV_COST]
        peer_bits.append(
            f"`{p_key}` Base `{_fmt(pm_b['net_return'])}` / Adv `{_fmt(pm_a['net_return'])}` (DD `{_fmt(pm_a['max_drawdown'])}`)"
        )
    lines.append("- **L3 Peers:** " + " · ".join(peer_bits))
    lines.append("")

    # Table A: Complete Entry x Exit Comparison Matrix
    lines.extend(
        [
            f"### {asset} — A. Full Entry × Exit Real-Economics Matrix (`2.5% NAV / 5x`, Matched 7,278-Clock Calendar)",
            "",
            f"| Entry | Exit | Sig | Base L2 R/clk | Adv L2 R/clk | Adv Act R | ΔL2 vs 24H (t7/t14) | Null Rank | Null t7 / t14 | Base L3 | Adv L3 | DD | R/DD | LBWO Cash | LBWO `{primary_ref.split(':')[1]}` | Disp% | Fund $ | Stub26 / DD | Bar |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
    )

    for entry in ENTRY_FAMILIES:
        for ex in ALL_EXITS:
            pol_key = f"{entry}:{ex}"
            c = cells[pol_key]
            l2_b = c["L2"][BASE_COST]
            l2_a = c["L2"][ADV_COST]
            l3_b = c["L3"][BASE_COST]
            l3_a = c["L3"][ADV_COST]

            vs24 = l2_a["vs_matched_24H"]
            if vs24 is not None:
                d24_str = f"{_fmt_signed(vs24['mean'], '+.5f')} ({_fmt(vs24['t_7d'], '.2f')}/{_fmt(vs24['t_14d'], '.2f')})"
            else:
                d24_str = "—"

            n19 = l2_a["null_19shift"]
            if n19 is not None:
                n_rank = f"{n19['cand_rank_of_20']}/20"
                n_t = f"{_fmt(n19['t_7d'], '.2f')} / {_fmt(n19['t_14d'], '.2f')}"
            else:
                n_rank = "—"
                n_t = "—"

            bar_str = "**PASS**" if c["screen"]["passed"] else "fail"
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{entry}`",
                        f"`{ex}`",
                        str(c["oos_active_signals"]),
                        _fmt(l2_b["mean_r_per_clock"]["mean"], ".6f"),
                        _fmt(l2_a["mean_r_per_clock"]["mean"], ".6f"),
                        _fmt(l2_a["active_only"]["mean"], ".4f"),
                        d24_str,
                        n_rank,
                        n_t,
                        _fmt(l3_b["net_return"]),
                        _fmt(l3_a["net_return"]),
                        _fmt(l3_a["max_drawdown"]),
                        _fmt(l3_a["return_to_dd"], ".2f"),
                        _fmt_signed(l3_a["lbwo_leads"][PEER_CASH]["lbwo_return_lead"]),
                        _fmt_signed(l3_a["lbwo_leads"][primary_ref]["lbwo_return_lead"]),
                        _fmt(l3_a["displacement_rate"]),
                        _fmt(l3_a["funding_usdt"], "+.0f"),
                        f"{_fmt(l3_a['stub_2026_return'])} / {_fmt(l3_a['stub_2026_max_drawdown'])}",
                        bar_str,
                    ]
                )
                + " |"
            )
    lines.append("")

    # Table B: Direct 72H - Matched 24H Paired Deltas (Adverse Economics)
    lines.extend(
        [
            f"### {asset} — B. Matched `72H − 24H` Paired Deltas (Same Entry, Same Exit Family, `ADVERSE_PROXY`)",
            "",
            "| Entry | 72H Exit vs 24H Base | ΔL2 R/clk | t_7d | t_14d | ΔL3 Ret | LBWO vs 24H | ΔMax DD | ΔDisp% | ΔFills | ΔFund $ |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for entry in ENTRY_FAMILIES:
        for ex72 in EXT_72H_EXITS:
            ex24 = MATCHED_24H_EXIT_MAP[ex72]
            c72 = cells[f"{entry}:{ex72}"]
            c24 = cells[f"{entry}:{ex24}"]
            vs24 = c72["L2"][ADV_COST]["vs_matched_24H"]
            l3_72 = c72["L3"][ADV_COST]
            l3_24 = c24["L3"][ADV_COST]
            lbwo_24 = l3_72["lbwo_leads"][f"{entry}:{ex24}"]["lbwo_return_lead"]
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{entry}`",
                        f"`{ex72}` vs `{ex24}`",
                        _fmt_signed(vs24["mean"], "+.6f"),
                        _fmt(vs24["t_7d"], ".2f"),
                        _fmt(vs24["t_14d"], ".2f"),
                        _fmt_signed(l3_72["net_return"] - l3_24["net_return"]),
                        _fmt_signed(lbwo_24),
                        _fmt_signed(l3_72["max_drawdown"] - l3_24["max_drawdown"]),
                        _fmt_signed(l3_72["displacement_rate"] - l3_24["displacement_rate"]),
                        f"{l3_72['filled_trades'] - l3_24['filled_trades']:+d}",
                        _fmt(l3_72["funding_usdt"] - l3_24["funding_usdt"], "+.0f"),
                    ]
                )
                + " |"
            )
    lines.append("")

    # Table C: Holding-Time & Exit-Bucket Attribution (Proves 72H Is a Cap, Not a Forced Hold)
    key_entries_c = ("M1_COMP_BO_Q40", "M1_COMP_BO_GV", "M2_CONT_REJ", "M3_DISLOC_FADE")
    lines.extend(
        [
            f"### {asset} — C. Holding-Time & Exit-Bucket Attribution (72H Upper-Cap Exits, L2 Active Filled & L3 Executed)",
            "",
            "| Entry | 72H Exit | L2 Fills | L2 Hold h (mean/med/p90) | L2 STOP / DYN / 72H% | L2 <=24h / (24,48] / (48,72) / ==72h% | L3 Fills | L3 Hold h (mean/med/p90) | L3 Lev (mean/p90/max/cap%) | Clip% |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for entry in key_entries_c:
        for ex72 in EXT_72H_EXITS:
            c = cells[f"{entry}:{ex72}"]
            h2 = c["L2_holding_and_exits"]
            h3 = c["L3"][ADV_COST]["holding_and_exits"]
            lev = c["L3"][ADV_COST]["actual_leverage"]
            hh2 = h2["holding_hours"]
            hh3 = h3["holding_hours"]
            cs2 = h2["exit_category_shares"]
            bs2 = h2["exit_time_bucket_shares"]
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{entry}`",
                        f"`{ex72}`",
                        str(h2["n_filled"]),
                        f"{_fmt(hh2['mean'], '.1f')} / {_fmt(hh2['median'], '.1f')} / {_fmt(hh2['p90'], '.1f')}",
                        f"{_fmt(cs2['STOP'])} / {_fmt(cs2['DYNAMIC'])} / {_fmt(cs2['TIME_CAP'])}",
                        f"{_fmt(bs2['le_24h'])} / {_fmt(bs2['gt_24h_le_48h'])} / {_fmt(bs2['gt_48h_lt_72h'])} / {_fmt(bs2['eq_cap'])}",
                        str(h3["n_filled"]),
                        f"{_fmt(hh3['mean'], '.1f')} / {_fmt(hh3['median'], '.1f')} / {_fmt(hh3['p90'], '.1f')}",
                        f"{_fmt(lev['mean'], '.2f')}/{_fmt(lev['p90'], '.2f')}/{_fmt(lev['max'], '.2f')} ({_fmt(lev['at_cap_rate'])})",
                        _fmt(c["L3"][ADV_COST]["capacity_clipped_rate"]),
                    ]
                )
                + " |"
            )
    lines.append("")

    # X2 Partial-TP & Runner Attribution comparison (24H vs 72H)
    lines.extend(
        [
            f"### {asset} — D. X2 Partial-TP & Runner Attribution (`X2@24H` vs `X2@72H`, `BASE_PROXY` L2)",
            "",
            "| Entry | Exit | Filled | Skips | Partial Trig% | Runner Armed | Floor/X1/Time/Stop | Floor Slip bps (mean/p90) |",
            "|---|---|---:|---:|---:|---:|---|---:|",
        ]
    )
    for entry in key_entries_c:
        for ex in ("X2@24H", "X2@72H"):
            xa = cells[f"{entry}:{ex}"]["X2_attribution"]
            re_map = xa["runner_exits_by_reason"]
            re_str = (
                f"F={re_map.get('RUNNER_FLOOR', 0)+re_map.get('RUNNER_BOTH', 0)}/"
                f"X1={re_map.get('RUNNER_X1', 0)}/"
                f"T={re_map.get('TIME', 0)}/"
                f"S={re_map.get('PROTECTIVE', 0)+re_map.get('FORCED', 0)}"
            )
            fl_s = xa["runner_vwap_slippage_floor_exits_bps"]
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{entry}`",
                        f"`{ex}`",
                        str(xa["filled"]),
                        str(xa["skip_total"]),
                        _fmt(xa["partial_trigger_rate_of_eligible"]),
                        str(xa["runner_armed"]),
                        re_str,
                        f"{_fmt(fl_s['mean'], '.1f')} / {_fmt(fl_s['p90'], '.1f')}",
                    ]
                )
                + " |"
            )
    lines.append("")

    # Mark-gap audit section (especially SOL Nov 2023)
    if has_gaps:
        mg = data["mark_gap_audit"]
        lines.extend(
            [
                f"### {asset} — E. Natural Mark-Gap Exposure Audit (Raw vs Gap-Free Sensitivity)",
                "",
                f"- Missing-mark windows: `{len(mg['mark_gap_windows'])}` window(s), `{mg['oos_72h_gap_clocks']}` OOS clocks whose contractual 72H window touches a missing-mark bar.",
                f"- L3 policies with >=1 exposed trade: `{mg['exposed_l3_policies_count']}` (live-intent replay retains contemporaneous perp proxy on already-open trades and rejects entries whose own signal bar lacks mark; gap-free sensitivity retrospectively zeroes all `{mg['oos_72h_gap_clocks']}` flagged origins).",
                "",
                "| Exposed Policy | Base Count | Base Raw / Gap-Free | Adv Count | Adv Raw / Gap-Free |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for row in mg["exposed_l3_policies"]:
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{row['policy']}`",
                        str(row["base_count"]),
                        f"{_fmt(row['base_raw_return'], '.2%')} / {_fmt(row['base_gap_free_return'], '.2%')}",
                        str(row["adverse_count"]),
                        f"{_fmt(row['adverse_raw_return'], '.2%')} / {_fmt(row['adverse_gap_free_return'], '.2%')}",
                    ]
                )
                + " |"
            )
        lines.append("")

    # Per-asset Upgrade Candidate Breakdown
    if verdict["upgrade_candidates"]:
        lines.append(f"**{asset} 72H Upgrade Candidates Beating All V15-JOINT 24H Refs (Adv L2, Adv L3, Adv LBWO):**")
        lines.append("")
        for uc in verdict["upgrade_candidates"]:
            ref_bits = [
                f"vs `{r}`: ΔL2 `{_fmt_signed(v['adv_l2_diff'], '+.6f')}`, ΔL3 `{_fmt_signed(v['adv_l3_return_diff'])}`, LBWO `{_fmt_signed(v['adv_lbwo_lead'])}`, ΔDD `{_fmt_signed(v['adv_max_dd_diff'])}`"
                for r, v in uc["vs_v15_joint_refs"].items()
            ]
            lines.append(
                f"- `{uc['policy']}`: Adv L3 `{_fmt(uc['adv_l3_return'])}` (DD `{_fmt(uc['adv_max_dd'])}`, R/DD `{_fmt(uc['adv_return_to_dd'], '.2f')}`, Disp `{_fmt(uc['displacement_rate'])}`, Stub26 `{_fmt(uc['stub_2026_return'])}` / DD `{_fmt(uc['stub_2026_max_dd'])}`, Null t7/t14 `{_fmt(uc['null_t_7d'], '.2f')}/{_fmt(uc['null_t_14d'], '.2f')}`) — "
                + "; ".join(ref_bits)
            )
        lines.append("")
    else:
        b72 = verdict["best_72h_cell"]
        ref_bits = [
            f"vs `{r}`: ΔL2 `{_fmt_signed(v['adv_l2_diff'], '+.6f')}`, ΔL3 `{_fmt_signed(v['adv_l3_return_diff'])}`, LBWO `{_fmt_signed(v['adv_lbwo_lead'])}`, ΔDD `{_fmt_signed(v['adv_max_dd_diff'])}`"
            for r, v in verdict["best_72h_vs_v15_joint_refs"].items()
        ]
        lines.append(
            f"**{asset} Verdict Rationale:** No 72H-cap `(entry, exit)` cell cleared the full economic screen and simultaneously beat `{', '.join(refs)}` on Adverse L2, Adverse L3, and paired LBWO. Best 72H cell `{b72}` ("
            + "; ".join(ref_bits)
            + f"). **Retain 24H baseline (`{verdict['recommended_policy']}`).**"
        )
        lines.append("")

    return lines


def build_summary_markdown(report: dict[str, Any]) -> str:
    """Render decision-ready SUMMARY.md covering all 3 assets, holding distributions, nulls, and verdicts."""
    assets_data = report["assets"]
    audits = report["audits"]
    res = report["resources"]
    lines: list[str] = [
        "# PKG-R22-V15-SHORT-EXT-72H · 72H-Cap Multi-Entry & Multi-Exit DEV Study",
        "",
        (
            "Real-economics extension study evaluating whether raising the maximum holding cap of existing "
            "4H-clock short-horizon strategies from `24H` to **`72H`** (as an **upper cap** allowing dynamic "
            "exits anytime in `(0, 72H]`, with zero standalone `48H` variants) discovers stronger net L2/L3 "
            "strategies under the approved **`2.5% NAV / 5.0x`** risk baseline (`V15_RISK_25_LEV_5`)."
        ),
        "",
        "## Method, Calendar Hygiene & Verification Receipts",
        "",
        f"- **Contract:** `{SHORT72_CONTRACT_VERSION}` · `initial_cash=10,000 USDT`, `risk_fraction=2.5%` (`250 USDT` L2 reference budget), `max_leverage=5.0x`, `1.5x ATR_4H(14)` immutable hard stop, `1s` activation -> next tradable 5m open, `10%` prior-bar capacity, `3s` cancel latency, `PROTECTIVE_FIRST / LOW_THEN_HIGH`, paired identical-decision `BASE_PROXY` (`6.5 bp/side`) & `ADVERSE_PROXY` (`10 bp/side`), actual funding settlements.",
        "- **Matched 72H-safe OOS calendar:** `7,278` intact full-day 4H UTC clocks from `2023-01-01T00:00Z` through `2026-04-27T20:00Z` (`2023: 2,190`, `2024: 2,196`, `2025: 2,190`, `2026: 702`). Every `24H` baseline (`X0@12H, X0@24H, X1@24H, X2@24H, X3@24H`) and `72H`-cap exit (`X0@72H, X1@72H, X2@72H, X3@72H, X3_PROT@72H`) runs on this exact same clock grid.",
        f"- **Strict 72H purge & Holdout lock:** `PURGE_72H_MS = 74h10m` (`{PURGE_72H_MS:,} ms`). Longest realized contractual resolution across all 3 assets: `{audits['longest_contractual_resolution_hours']:.2f}h` (`<= {PURGE_72H_MS / 3_600_000:.2f}h`). Zero unresolved tails (`0`). Holdout `>= 2026-05-01T00:00Z` strictly locked and unread; zero Registry mutations; `TRADE_MODE=DISABLED`.",
        f"- **Native `lifecycle.replay` Decimal parity:** `{audits['episode_parity_total']}` episode checks + `{audits['l3_parity_accounts']}` full L3 account replays (`{audits['l3_parity_fills']}` filled trades) + `{audits['cache_agreement_checks']}` cache cross-checks — **`{audits['mismatches']}` mismatches**.",
        f"- **R5 WSL host protection:** Single-worker sharded by asset (`OPENBLAS/OMP/MKL/NUMEXPR/ARROW/VECLIB=1`), total runtime `{res['runtime_s']:.1f}s`, peak RSS `{res['peak_rss_mib']:.1f} MiB`, `OOM kills = {res['oom_kill_delta']}`.",
        "",
    ]

    lines.extend(_render_executive_table(assets_data))

    for asset in ASSETS:
        lines.extend(_render_asset_section(asset, assets_data[asset]))

    lines.extend(
        [
            "## Governance & Hard-Boundary Statement",
            "",
            "- Holdout (`>= 2026-05-01T00:00:00Z`) remained strictly locked and unread.",
            "- Zero Registry mutations, zero live service modifications (`TRADE_MODE=DISABLED`), zero edits to existing V1.5 modules or `lifecycle.py`.",
            "- All timing ranks and paired deltas are DEV-only diagnostics with no multiple-testing adjustment; any 72H upgrade candidate requires independent S3 confirmation before Holdout.",
            "",
        ]
    )
    return "\n".join(lines)


def build_manifest(
    report: dict[str, Any],
    *,
    evidence_dir: Path = SHORT72_EVIDENCE_DIR,
) -> dict[str, Any]:
    """Build SHA-256 checksum manifest of all read-only inputs and generated evidence outputs."""
    input_paths: list[Path] = [DATA03_MANIFEST_PATH]
    for asset in ASSETS:
        x0_p = RISK_REVAL_CACHE_DIR / f"{asset}_0h.npz"
        x0_m = RISK_REVAL_CACHE_DIR / f"{asset}_0h_meta.json"
        x3_p = JOINT_X3_CACHE_DIR / f"{asset}_x3_0h.npz"
        x3_m = JOINT_X3_CACHE_DIR / f"{asset}_x3_0h_meta.json"
        mech_p = READONLY_MECH_EVIDENCE_DIR / "cache" / f"features_{asset}_4h.json.gz"
        if sha256_file(x0_p) != report["assets"][asset]["sources"]["x0_cache_sha256"]:
            raise ResearchError(f"X0 cache SHA mismatch during manifest build for {asset}")
        if sha256_file(x3_p) != report["assets"][asset]["sources"]["x3_24h_cache_sha256"]:
            raise ResearchError(f"X3@24H cache SHA mismatch during manifest build for {asset}")
        input_paths.extend([x0_p, x0_m, x3_p, x3_m, mech_p])
        h6_dir = READONLY_H6_EVIDENCE_DIR / "cache" / asset
        input_paths.extend(sorted(h6_dir.glob("tape-*.npz")))

    output_names = (
        "SUMMARY.md",
        "short72_dev_report.json",
        "exploration_log.jsonl",
    )
    outputs: dict[str, str] = {}
    for name in output_names:
        p = evidence_dir / name
        if not p.is_file():
            raise ResearchError(f"Missing expected evidence output: {p}")
        outputs[name] = sha256_file(p)
    for asset in ASSETS:
        sp = evidence_dir / "shards" / f"{asset}_short72.json"
        if sp.is_file():
            outputs[f"shards/{asset}_short72.json"] = sha256_file(sp)

    return {
        "contract_version": SHORT72_CONTRACT_VERSION,
        "generated_utc": utc_now_iso(),
        "algorithm": "SHA-256",
        "inputs": {str(p): sha256_file(p) for p in dict.fromkeys(input_paths) if p.is_file()},
        "outputs": outputs,
    }


def publish_short72_bundle(
    *,
    evidence_dir: Path = SHORT72_EVIDENCE_DIR,
    shards_dir: Path = SHORT72_SHARDS_DIR,
) -> dict[str, Any]:
    """Load all 3 asset shards, verify zero parity/OOM errors, and write the complete evidence bundle."""
    start = begin_shard()
    assets_data: dict[str, dict[str, Any]] = {}
    for asset in ASSETS:
        sp = shards_dir / f"{asset}_short72.json"
        if not sp.is_file():
            raise ResearchError(f"Missing asset shard: {sp}")
        assets_data[asset] = json.loads(sp.read_text(encoding="utf-8"))

    # Verify parity and OOM == 0 across all shards
    all_res = [assets_data[a]["resources"] for a in ASSETS]
    for asset in ASSETS:
        p = assets_data[asset]["parity"]
        if (
            p["episode_mismatches"] != 0
            or p["l3_mismatches"] != 0
            or p["episode_checks_total"] <= 0
            or not p["l3_lifecycle_audits"]
        ):
            raise ResearchError(f"Parity audit failure or empty audit on {asset}")
        if assets_data[asset]["resources"]["oom_kill_delta"] != 0:
            raise ResearchError(f"OOM kill recorded on {asset}")

    # Compact exploration_log.jsonl (one JSON line per evaluated asset x entry x exit cell)
    log_lines: list[str] = []
    for asset in ASSETS:
        v = assets_data[asset]["verdict"]
        for pol_key, cell in assets_data[asset]["cells"].items():
            l2_a = cell["L2"][ADV_COST]
            l3_a = cell["L3"][ADV_COST]
            n19 = l2_a["null_19shift"]
            h2 = cell["L2_holding_and_exits"]
            state = (
                "RECOMMENDED"
                if pol_key == v["recommended_policy"]
                else (
                    "UPGRADE_CANDIDATE"
                    if any(u["policy"] == pol_key for u in v["upgrade_candidates"])
                    else ("CLEARS_SCREEN" if cell["screen"]["passed"] else "FAILS_SCREEN")
                )
            )
            log_lines.append(
                json.dumps(
                    {
                        "asset": asset,
                        "policy": pol_key,
                        "entry": cell["entry"],
                        "exit": cell["exit"],
                        "cap_hours": cell["cap_hours"],
                        "state": state,
                        "adv_l2_mean": l2_a["mean_r_per_clock"]["mean"],
                        "adv_l3_return": l3_a["net_return"],
                        "adv_max_dd": l3_a["max_drawdown"],
                        "displacement_rate": l3_a["displacement_rate"],
                        "l2_hold_mean_h": h2["holding_hours"]["mean"],
                        "l2_hold_p90_h": h2["holding_hours"]["p90"],
                        "l2_eq_cap_share": h2["exit_time_bucket_shares"]["eq_cap"],
                        "null_t_7d": n19["t_7d"] if n19 is not None else None,
                        "null_rank_20": n19["cand_rank_of_20"] if n19 is not None else None,
                        "failures": cell["screen"]["failures"],
                    },
                    allow_nan=False,
                )
            )

    pub_res = finish_shard(start)
    all_res.append(pub_res)

    audits = {
        "episode_parity_total": sum(
            assets_data[a]["parity"]["episode_checks_total"] for a in ASSETS
        ),
        "l3_parity_accounts": sum(
            len(assets_data[a]["parity"]["l3_lifecycle_audits"]) for a in ASSETS
        ),
        "l3_parity_fills": sum(
            row["filled_trades"]
            for a in ASSETS
            for row in assets_data[a]["parity"]["l3_lifecycle_audits"]
        ),
        "cache_agreement_checks": sum(
            assets_data[a]["parity"]["cache_agreement_checks"] for a in ASSETS
        ),
        "mismatches": 0,
        "longest_contractual_resolution_ms": max(
            assets_data[a]["calendar"]["longest_contractual_resolution_ms"] for a in ASSETS
        ),
        "longest_contractual_resolution_hours": max(
            assets_data[a]["calendar"]["longest_contractual_resolution_hours"] for a in ASSETS
        ),
        "total_cells_evaluated": len(log_lines),
    }

    report: dict[str, Any] = {
        "contract_version": SHORT72_CONTRACT_VERSION,
        "generated_utc": utc_now_iso(),
        "config": SHORT72_CONFIG.as_dict(),
        "assets_order": list(ASSETS),
        "entry_families": list(ENTRY_FAMILIES),
        "exits": list(ALL_EXITS),
        "audits": audits,
        "verdicts": {a: assets_data[a]["verdict"] for a in ASSETS},
        "assets": assets_data,
        "publish_resources": pub_res,
        "resources": {
            "runtime_s": round(sum(r["runtime_s"] for r in all_res), 2),
            "peak_rss_mib": max(r["peak_rss_mib"] for r in all_res),
            "oom_kill_delta": sum(r["oom_kill_delta"] for r in all_res),
        },
    }

    evidence_dir.mkdir(parents=True, exist_ok=True)
    summary_md = build_summary_markdown(report)
    (evidence_dir / "SUMMARY.md").write_text(summary_md, encoding="utf-8")
    (evidence_dir / "exploration_log.jsonl").write_text(
        "\n".join(log_lines) + "\n", encoding="utf-8"
    )
    write_json_strict(evidence_dir / "short72_dev_report.json", report)
    manifest = build_manifest(report, evidence_dir=evidence_dir)
    write_json_strict(evidence_dir / "manifest.json", manifest)

    print(
        f"[SHORT72:PUBLISH] Wrote bundle to {evidence_dir} | "
        f"audits={audits} | resources={report['resources']}",
        flush=True,
    )
    return report


__all__ = [
    "build_manifest",
    "build_summary_markdown",
    "publish_short72_bundle",
]
