# QUANT — Active Queue

**As of 2026-12-25 (UTC+08) · Open Work Only.** Completed packages (Batch 1, S1/S2, Studio Hardening `adb1c4c`, Wave 2 `de4b512`, Swarm R1/R2, FOUND-R, S-PACK-1/2, Pack A `15c1134`, Data R1/R1B `ab5f82c`, Global V1 `e252960` + Astra QA) are indexed in [PROJECT_STATE](PROJECT_STATE.md). Grants no hard-boundary actions.

## Track 1 — Offline Strategy Research (`e252960` + Astra `P1-R1`)

Charter: [STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md) · Capital tiers: **`$5,000` primary / `$1,000` scaling / `$500` micro live-pilot**.

| Priority / Status | Work Item | Scope & Base Pin | Route & QA | Exit Criteria |
|---|---|---|---|---|
| **`P0 · READY_FOR_ISOLATED_PREP`** | **Export & `J3` `0`-Diff Parity (`DEF-3M` & `BAL-3M` only)** | Explicitly encode the `SPACK1_TA2_REF_3M_H42` swap (currently harness-injected in Global V1 `phase3a/run_phase3a_native.py`) into `studio.export` for **`SP2_DEFENSIVE_RB5_R1B_3M`** (primary `$5k`) and **`SP2_BALANCED_RB5_R1B_3M`** (secondary `$5k`); emit `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` bound to `studio_ref_panel_v2` (`e6f3fe16...`) & `dev_file_manifest_r1b_repaired.json` (`39341799...`) | `AGY` Neon High -> independent opposite-family Astra `J3` QA | `100%` `0`-diff Research↔Runtime replay in `-I -S -B` pure-stdlib isolation; `5/5` frozen Core intact; `Alpha` stays `HOLD`; zero Registry/live promotion |
| **`P1 · P1_CLOSED_IN_SUPPLEMENT / 6_P2_OPEN`** | **Global V1 `global.patch` & 6 P2 Closeout** | `QA-STAGE-CLOSEOUT-ASTRA-20261225/P1-R1` closed `BREADTH` & `RANK` offline (`25/25` seals; original sealed Global V1 bundle preserved). Open non-blocking P2s: `G1_EPS` (`1e-12` exposure epsilon), `FUNDING` (`SOL` 2h->8h trailing check), `BTC_SHARE` (R1B table denominator), `CLOCK` (Phase 5 UTC day boundary), `FEES` (matched-size unnetted comparator), `SUMMARY` (report count/extrema generation) | Controller direct or `AGY` Helium High | Decide tolerance/fix for `G1_EPS` before `J3` export; resolve remaining P2 diagnostics cleanly without breaking sealed provenance |
| **`P2 · DEFERRED`** | **S-PACK-3 Discovery & Broad Refactoring** | Deferred per Owner priority until current selection (`DEF-3M`/`BAL-3M`) and an authorized pilot are operational | Deferred | Re-open only after `J3` parity and Owner-authorized pilot bring-up |

## Track 2 — Trading Infrastructure & Live Cutover (`cdebdff` / `967fb69`)

Contracts: [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) · Roadmap: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md).

| Priority / Status | Work Item | Scope & Base Pin | Route & QA | Exit Criteria |
|---|---|---|---|---|
| **`P0 · OFFLINE_VERIFIED / UPGRADE_REHEARSAL_PENDING`** | **Pack B + `S2_UPGRADE` (`cdebdff`) Pre-Cutover** | `P1-R1/infra.patch` integrated byte-for-byte on `t3/7f925b71 @ cdebdff` (`261/261` `tests/infra20/`, `9/9` S2 focused, `ruff` clean, `72/72` stdlib AST `0` violations, `5/5` frozen Core, heartbeat `100755`). Verify clean-cache upgrade behavior (legacy points without `fetched_ms` discarded until verified post-close refresh) alongside converged Stage A APK (`967fb69`) | Controller / Owner | Clean-cache upgrade rehearsal verified on target host prior to physical qualification & VPS deploy |
| **`P0 · OWNER_DEVICE_GATE`** | **Physical Android 15 `T1-T6` + VPS Deploy + Feishu Retirement** | Verify real self-hosted `ntfy` stopped-state receipts (`T1-T6`) on physical Android device, deploy converged runtime (`cdebdff` + `967fb69` APK) behind private Tailscale Serve + mandatory auth, then archive `packages/quant_agent_bridge` (`archive/infra-1.0-feishu-final`) | Owner + Controller | Physical `T1-T6` & missed-receipt escalation pass before retiring legacy `quant-s6-radar`/`hermes` fallback |
| **`P1 · CANDIDATE_AND_OWNER_GATED`** | **Shadow / `$500` Micro Live-Pilot -> `Stage B` (`J4 -> J5`)** | Zero-capital `L4 Shadow` / `$500` micro live-pilot (`BAL` ES comparator note at `$500`) -> real venue-wire/testnet qualification + `J4` micro-order canary (Algo-SL, restart `EXEC-08`, Kill Switch) -> Owner-authorized `Stage B` | Owner-gated | `J3` `0`-diff pass + real venue-wire/rules verification + Registry update + explicit Owner `LIVE_OWNER_CONFIRMED` grant (`TRADE_MODE=DISABLED`) |
| **`P1 · DELIVERED_43_OF_44`** | **Neon Windows Bridge V4.1.0 Cold-Boot (`A44`)** | `PKG-BRIDGE-V41-FULL-EXECUTION` reported `43 PASS / 0 FAIL / 1 BLOCKED` (`A44` cold WSL boot deferred to protect active sessions) | Owner + Controller | Verify cold WSL boot recovery at a safe maintenance window |

## Execution rules

Follow [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md) (standalone T3 dispatch, tiered AGY routing, zero-T3-quota direct fallback, outer R5 `flock` with `spawn + mmap` `workers=4-6`, QA read-only isolation) and the four hard boundaries in [AGENTS](../../AGENTS.md).
