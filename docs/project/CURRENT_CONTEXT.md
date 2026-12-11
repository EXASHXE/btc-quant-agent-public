# QUANT — Current Context

**Snapshot:** 2026-12-11 (UTC+08), 12:35 Owner-authorized GitHub push, worktree prune, and `v1.3.0-runtime-be3d120` production upgrade reconciliation. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. Engineering `main` (local and remote `be3d120`) houses the pure four-package runtime core (`quant_transport`, `quant_runtime`, `quant_core`, `quant_agent_bridge`), while `quant_research` is separated onto local dedicated branch `research/foundation` (`15b4414`). Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

V6.11 UI remains frozen at e7df491 and Owner-accepted live. The installed production runtime has upgraded from composite `v1.3.0-runtime-c53acbf` to single-HEAD four-wheel `v1.3.0-runtime-be3d120` with `quantctl doctor` healthy and rollback artifacts retained. Post-upgrade natural Radar scan and Feishu delivery ACK on `be3d120`, as well as production G-H5 native publication and automatic original-card writeback, remain unverified.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- Owner accepted V6.11 real-card UI and directed UI freeze, main integration and formal Hermes route. Frozen UI e7df491; release assembly 6dbb830; scanner compatibility delta c84ca11. Base independent ACCEPTED_OFFLINE is cited by release receipt; exact hotfix QA not established.
- Production V6.11 deterministic UI is OWNER_ACCEPTED_LIVE on c84ca11 after a production send with provider ACK. Preserve frozen UI e7df491. This does not qualify AI, app-initiated original-card PATCH, routine delivery or the compatibility delta for independent QA.
- RADAR-PERF-01 07fdf0f is LIVE in the production Radar runtime after Neon ACCEPTED_OFFLINE and Owner authorization. The 09:45 full plan published five latest cards; journal checkpoint exact-hit, preparation 955ms, 48 attempts, 63 requests / 93 weight, zero retries, 59.566s CPU and 1.4 GiB peak RSS. A fresh systemd process confirmed post-scan exact checkpoint hit in 558ms and DB SHA parity. Timer active; rollback backup retained. No strategy, UI, trade or AI V3 change.
- Sol WEB reported production AI cost containment on Dec 11: V3 background advisory and legacy Radar event advisory off; manual V3 entry retained. Radar configuration preflight passed on a no-active-symbol run; post-change Feishu delivery remains unverified.
- Olympus cutover and G-H4 remain accepted within scope. NB-03 d150377 proved real AI and same-card PATCH after a Sandbox click; Neon accepted the tested behavior with production and live idempotency explicitly deferred. B02 and OPS-01 stay open for production proof.
- Original DATA launches failed during the ACP/T3 transport incident; replacement tasks subsequently completed. T3 MCP thread list works at this checkpoint. Prior network rule reload correlated with intermittent T3 Connect failure; specific causality and durable fix remain unverified. TUN stays off; preserve current working network absent recurrence.

## Current research and engineering

- Canonical trial accounting is now **M_global=34 / DSR_INCREMENT=+15** relative to M=19. Trial #30 is L2_FAIL / NO_STRATEGY_CHANGE. Trial #31 is L2_PASS only against a price-only comparator and does not establish superiority to Frozen B2.
- **Trial #32 Option B (S02-V2-ATR-FLOOR): L2_FAIL / NO_STRATEGY_CHANGE.** Sol WEB independently supported the negative result (3/6 positive quarters, below 4/6; reported primary DSR 0.2081) but marked the full package PARTIAL_ACCEPTANCE. Trial #32 remains counted; no retry or strategy change.
- On Trial #32 pre-outcome commit 3d7d605d, S2-F03 is closed within reviewed scope. Downstream ab0a35e2 closes the two reproduced F02 bypasses in scoped Sol technical QA; the simulator caller incompatibility remains. Original pre-run authorization and actual executed provider family remain unverified. No actual Holdout or Option A outcome access was established.
- S1-R2 01d2cd2b is **ACCEPTED_OFFLINE** after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is absent from SHA256SUMS. Defer both to Stage 2B shadow wiring; do not create separate microtasks.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at that revision. Orthogonal L1 head 549d8353 remains PARTIAL_ACCEPTANCE/HOLD: VOL_COMP drop retained; Structural Coil and Funding Regime Flip are feasibility candidates only, pending practical reader and funding continuity correction.
- The machine-readable research registry remains v0.3.12 with Runtime eligibility OPPORTUNITY_ONLY; no registry promotion occurred. Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS; retain literal-counter, ephemeral-key, and cross-lineage lot_step caveats.
- Trial #32 does not qualify a strategy. CROWDING_EXHAUSTION_SWING_REV_V1 remains a prospective Stage 2B shadow candidate only; Stage 2B stays default-off pending its separate Owner authorization.

## Hybrid ML transition — data foundation delivered

- DATA-01 inventory and DATA-02 R2 foundation delivered; replacement T3 threads completed. DATA-02 R2 8daa587 has correct ab0a35e2 ancestry per handoff, 49 Worker tests, manifest adapter, row-wise availability and duplicate conflict fixes. Do not reuse the failed original worktree.
- DATA-03 R2 bff3d95 repaired the major timestamp gaps, published 44 logical entries in active inventory; its ACCEPTED_OFFLINE/27 tests are cited by DATA-04 R2 handoff. Exact QA receipt not re-opened here. Four SOL index 5m bars remain genuinely missing per backfill report.
- DATA-04 R2 fc1db68 is Sol ACCEPTED_OFFLINE. Full v2 store: 1,119 partitions, 2,815,152 feature rows, 65 features. This is a shared research input, not an efficacy result.
- ML-02B R6 and ML-03B R3 passed scoped offline QA. Subsequent Trials #33 and #34 both completed and failed their prespecified gates: no strategy change. The execution package is partially accepted; Trial #34 needs an append-only explanation of an exit identity mismatch, not a rerun.
- Practical data/research first; no indiscriminate bulk AggTrades/full L2, enterprise defensive framework or unnecessary gates. Historical exposed windows remain development evidence.

## Runtime foundation

- Sol accepted Runtime/Hermes Closure R3 656402d offline; integration 7762b169 matches its file tree. Phase 2 wiring 9a7a53bd was subsequently merged. The Linux runtime configuration is present, but full production caller adoption and the new release transaction remain unverified.
- Hybrid ML remains independent on the pinned v2 feature store. Coordinate only shared interfaces; do not rebase research onto an unaccepted runtime candidate.

- Runtime Finalization is Neon ACCEPTED_LIVE on the prior `c53acbf` composite scope.
- **R3 + R4 Joint Closeout, Push, Cleanup & Production Cutover (2026-12-11):** Neon WEB (`QA-NEON-R4-20261211-01`) and Sol WEB (`HANDOFF-NEON-TO-SOL-R3R4-SIGNOFF-20261211`) completed cross-family offline QA; Owner closed the historical R3 full-command 10s Track C gate (internal `<= 10.0s` assertion controls) and authorized local integration, remote push, worktree cleanup, and production upgrade. Remote `origin/main` is now `be3d120` (`research/foundation` remains local at `15b4414`); 77 clean historical worktrees (~1.42 GiB) were removed with zero local branch deletions. Production switched to single-HEAD four-wheel `v1.3.0-runtime-be3d120` after syncing the Advisory V3 skill from `3.0.0` to `3.0.1` (backup retained); `quantctl doctor` passed, Hermes Gateway remained uninterrupted, all AI cost-containment switches remained unchanged, and `c53acbf` rollback artifacts are retained. Natural post-upgrade Radar scan/ACK observation remains pending.

## Non-negotiable invariants

- HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED.
- TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED. No order route or live trade authority.
- No further strategy promotion, registry eligibility change, outcome-bearing trial, Stage 2B activation, production deployment, or live provider action without its exact separate Owner authorization.
- Layer 1 public market data is bounded to approved routes. Layer 2 private user data is read-only and default-locked absent its exact grant. Layer 3 trade remains disabled.
- Preserve sealed evidence, immutable trial accounting, exact source pins, and cross-family QA.

## Roles and execution defaults

Sol and Neon are coequal Controllers; each family has Infrastructure and Strategy Research [bootstraps](../INDEX.md#choose-a-role-bootstrap). Name one accountable Controller per task. Default is read-only planning and NO_AUTO_DISPATCH. Review across model families; verify actual execution identity. Workers cannot self-accept or dispatch follow-on work.

For parallel work, use the routing contract: stagger task launches; group multiple AGY tasks on one available AGY account within a batch when feasible; rebalance AGY-A/B over successive batches; preserve long-run approximate 1:1:1 substantive workload across Codex, AGY-A, and AGY-B. Prefix-cache reuse is provider-managed and unguaranteed. Do not trade correctness or useful parallelism for speculative cache savings.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for current task ownership and next actions.
- [Project state](PROJECT_STATE.md) for evidence details and exact limitations.
- [Product roadmap](PRODUCT_ROADMAP.md) for Owner product decisions.
- [Research registry](../RESEARCH_REGISTRY.md) for research eligibility.
- [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md) for historical data and multi-mechanism model research.
- Governance and architecture documents only when the task requires them.
