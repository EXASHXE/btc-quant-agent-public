# QUANT — Active Queue

**As of 2026-12-23 (UTC+08) · Dual-Track Live Queue.** Sole active task queue. All closed R2.2, Step 4, and completed Infra packages are indexed in [PROJECT_STATE](PROJECT_STATE.md); retired Feishu/V6/Hermes items are excluded. Grants no hard-boundary actions.

## Track 1 — Offline Strategy Research (`quant_research.studio @ 13f170f`, `workers=1`)

Charter & execution plan: [STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md) · Capital convention: **`$5,000` primary objective acceptance / `$1,000` intermediate scaling / `$500` micro live-pilot (shadow-replacement)** (`$500` skip alone is not an alpha veto).

| Priority / Status | Work Item | Scope & Base Pin | Route & QA | Exit / Stop Criteria |
|---|---|---|---|---|
| **`P0 · READY`** | **Batch 1 Tier 1 Exact-5m Reproduction Leaderboard** | Migrate 9 remaining `ABC-RESEARCH` high-potential strategies into `studio` (`13f170f`) and run alongside 6 built-in PACK-2 baselines across `$5,000 / $1,000 / $500` exact-5m `L3_fast` + finalist `L3_audit` | `AGY-A Neon High` -> opposite-family QA (`Astra`) for finalists | Ranked after-cost exact-5m leaderboard (`workers=1`, `0` OOM, sealed receipts); zero promotion without independent QA |
| **`P1 · AFTER_BATCH_1`** | **Wave 2 Legacy Code, Branch & Cold Evidence Cleanup** | Create immutable annotated archive tags, retire `~132k LOC` superseded runners (`r22/`, `step4/lanes/w1_*/w2_*/l3_*`, `step42_*`, `v2/`), prune archived branches, compress cold evidence per `CLEANUP_BLUEPRINT.md` | Controller + `AGY-A` (`gemini-helium` / `Neon`) | All 17 Tier 1 reproduced first; tags verified; zero deletion of Wave 3 raw/sealed data or canonical QA receipts |
| **`P0 · CONTINUOUS`** | **Post-R1 Strategy Discovery (`R1–R8`) & Batch 2 Tier 2 Check** | Single-asset/single-side & `6h–3d` (`1–3d` primary, `6–24h` selective) discovery + Tiers 1–4 dynamic mechanisms on `studio`, plus Batch 2 Tier 2 parity checks | `AGY-A -> AGY-B` (`Neon High/xHigh`) + `Astra Local` periodic audit | 1–3 robust after-cost candidates clearing `$5,000` primary tier, ablation proof, and L2/L3 causal fidelity (`CASH` incumbent otherwise) |
| **`P1 · ON_CANDIDATE`** | **Export & `J3` Runtime Parity** | Extend `studio.export` as needed (per QA P2-1) to emit pure-stdlib `StrategyPluginV2` + `candidate_manifest.json` for winning candidate and verify `0`-diff parity against `quant_core.execution_kernel` | `AGY-A Neon High` -> opposite-family QA | `100%` `0`-diff Research↔Runtime parity in `-I -S -B` pure-stdlib isolation; `5/5` frozen Core files intact |

## Track 2 — Trading Infrastructure & Live Cutover (`Infra 2.0`)

Normative contracts: [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) · Product baseline: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md).

| Priority / Status | Work Item | Scope & Base Pin | Route & QA | Exit / Stop Criteria |
|---|---|---|---|---|
| **`P0 · READY_PARALLEL`** | **`P1-B` Neon Opposite-Family QA (`37f363c`)** | Independent offline audit of Astra-delivered Binance USD-M Layer 3 live adapter (`feat/infra20-stage-b-adapter-20261221 @ 37f363c`, `TRADE_MODE=DISABLED`) and convergence plan with `967fb69` | `Neon Local` / `AGY-A Neon High` (opposite-family QA of Astra) | Full offline mock fault matrix, pure-stdlib `packages/` boundary, `5/5` frozen files, `SHA256SUMS OK`, zero live calls |
| **`P1 · OWNER_DEVICE_GATE`** | **Physical Android 15 `T1–T6` + VPS Deploy + Feishu Retirement** | Verify real self-hosted `ntfy` stopped-state receipts (`T1–T6`) on target phone, deploy converged runtime (`967fb69`) behind private Tailscale Serve + mandatory auth, then archive `packages/quant_agent_bridge` (`archive/infra-1.0-feishu-final`) | Owner + Controller | Physical `T1–T6` & missed-receipt escalation pass before retiring legacy `quant-s6-radar`/`hermes` fallback |
| **`P1 · CANDIDATE_AND_OWNER_GATED`** | **Shadow / `$500` Micro Live-Pilot -> `Stage B` (`J4 -> J5`)** | Zero-capital `L4 Shadow` / `$500` micro live-pilot -> `J4` micro-order canary (Algo-SL, restart, Kill Switch) -> Owner-authorized `Stage B` automated execution | Owner-gated | Winning strategy independent QA + `P1-B` Neon QA + Registry update + explicit Owner `LIVE_OWNER_CONFIRMED` grant |

## Execution & dispatch rules

Follow [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md) for standalone top-level T3 threads (no subagents), exact-base idle worktree verification, tiered AGY routing (`gemini-helium` simple -> `AGY-A Orchestrator(Neon)` or `Neon -> Helium` moderate -> `gemini-4-neon` core; `Astra` extreme-difficulty / opposite-family QA / Owner-explicit), outer R5 `flock` serialization, `studio` `workers=1` default (QA P2-2), and the four hard boundaries.
