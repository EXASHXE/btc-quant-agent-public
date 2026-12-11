> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.4 — Final Master Blueprint

**Plan ID:** `PLAN-NEON-SOL-V14-MASTER-FINAL-20261203`
**Source:** Neon WEB consolidated planning handoff; Sol proposal `PLAN-SOL-NEON-SCI03-SWARM-20261203`; Sol concurrence `CONCUR-SOL-PRAGMATIC-EXEC-20261204`.
**Status:** `PLANNING_SYNC / NO_AUTO_DISPATCH`. This is the final sequencing baseline, not an execution grant.
**Snapshot:** Neon-supplied 2026-12-03 14:40 UTC; local metadata and sealed report inspected at approximately 16:10 UTC.
**Precedence:** Refines the [three-wave plan](V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). [PROJECT_STATE](../../../project/PROJECT_STATE.md) owns milestone truth; [ACTIVE_QUEUE](../../../project/ACTIVE_QUEUE.md) owns current task state; exact sealed task contracts own execution scope.

## 1. Current evidence and source lineage

| Lane | Baseline | Evidence classification |
|---|---|---|
| Installed operations | main `e447fa74fc82957c12659892e8c0b9c19779de36` clean | Main source metadata directly inspected; installed 1.3.0 and active timers inherited from prior observation, not remeasured |
| A operations | `afbf62d9debbe8e8a1c9224eca1225903438be08` | Accepted prior scope; dual-mode 1289/1289 each and manifest |
| Guardian B | `6a0259c184adc6c2bd7ec907cd5c05c10c88e0a5` | Neon scoped acceptance 130/130 reproduced, Worker 139/139; G-F03 cache rollback retained |
| CLIENT-01 C | `a59cf916851ea77edea172eef0b5923081cfc2e2` | Sol source/contract PASS; independent regression pending R5 |
| SCI-02 | `2772cbe04972249c84b2a6d677607cb8023da81c` | Neon W1.5B acceptance 261/261 reproduced |
| W2 R2 | `PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203` | Completed Worker evidence 8/8 verified; INCONCLUSIVE; independent QA pending |
| TRADE-01B/C | respective isolated bases e447fa74 / a59cf916 | Task prompts and detached hashes verified; delivery not observed |

Neon's 14:40 UTC running snapshot (7/7 admitted, 99.983% minimum WF stream coverage, R1 5/7, swap pressure, WF1 hourly 6 vs four-hour 1) is a supplied historical checkpoint. Superseding directly inspected sealed report: 7/7 signed admissions; 408,897 conserved lane decisions; WF Swing Short native 1H 32 vs 4H 5; frozen S01/S02/S03 complete fills 310/21/5, RH1 310/94/37; R2 Worker INCONCLUSIVE. Do not infer the RH1 rerun is newly authorized or that 807/957 reported pairs are independent fills. Review definitions, denominator conservation, fold/symbol minima and outcome firewall before scientific disposition. Seal `825ef7c4236fc1bb087ede1ebb3e4163f6229422259ce289e6918c97c87054d2`. Evidence-local ledger reports M_global=19, reserved upper bound 19, DSR increment=0. These are sealed report claims, not independent scientific reproduction. R2 authorization reference: OWNER-AUTH-W2-R2-GATE-R1R2-BLINDED-DEV-20261203.

## 2. Five-lane master dependency map

```mermaid
flowchart TD
    A[P0-A A+B emergency prep] --> AQ[Neon independent QA]
    AQ --> AD[Separate Owner deployment decision]
    B[P0-B R1/R2 delivered] --> BQ[Neon firewall QA and Sol statistics]
    BQ --> BD{Scientific decision}
    BD -->|Feasible and separately authorized| R3[EXP-1 Stage 2A]
    BD -->|Eligible starvation only| RH[At most one authorized pre-outcome RH1 revision]
    RH --> BD
    BD -->|Insufficient or cutoff| N[NO_STRATEGY_CHANGE]
    C[P0-C SCI-03 Phase A] --> CQ[Integrate accepted SCI-02 evidence or stopping decision]
    R3 --> CQ
    N --> CQ
    CQ --> SQ[Sol independent scientific QA]
    T[P1-A TRADE-01 A/B/C] --> TI[TRADE-01-INT separately authorized]
    CL[Sol CLIENT-01 regression] --> TI
    A --> O[ABC operations integration]
    CL --> O
    O --> F[P1-B FINAL-INTEGRATION-ABC-SCI-TRADE]
    SQ --> F
    TI --> F
    F --> Q[Unified pins dual-mode regression manifest and independent QA]
    Q --> REL[Separate Owner general release decision]
```

Emergency deployment is independent: it must not await SCI-02, SCI-03 or TRADE-01. An accepted emergency source slice, not necessarily its live deployment, is an input to ABC integration. Phase B of SCI-03 is optional and is not a release gate.

## 3. Lane contracts and decisions

| Lane | Package / requested route | Required exit |
|---|---|---|
| P0-A | PKG-V13-EMERGENCY-AB-SLICE-PREP-20261203; Codex High / Neon QA; isolated feat/v1.3-emergency-ab-slice | A+B offline merge, dual-mode regression, cache v2-to-v1 backup/rollback proof, manifest. Owner separately decides deploy. Historical Guardian 31/120 (25.83%) failures exceeded 10% threshold; no new live protection claim. |
| P0-B | Existing W2 R2 Codex / Neon QA + Sol Gate R2 co-audit | Verify sealed evidence and statistical feasibility. If qualified, separate R3 grant; reserve +3 capacity, count only on access. If eligible starvation, at most one pre-outcome authorized RH1 amendment and rerun; do not count existing counterfactual as a new qualifying experiment. Otherwise no change. |
| P0-C | PKG-V14-SCI03-QUANT-STRATEGY-ML-RESEARCH-SWARM-20261203 Phase A; Antigravity /swarm / Sol QA | Accepted 12-section scientific report, shortlist and decisions; see [SCI-03 contract](../architecture/SCI03_SWARM_EXECUTION_CONTRACT.md). |
| P1-A | CLIENT-01 unchanged SHA regression Sol; TRADE-01A Codex High / Neon QA; B AGY-A High / Sol QA; C AGY-B High / Sol QA | Frozen shared [trade contract](../../../architecture/TRADE_EXECUTION_CONTRACT.md), disjoint writes, offline fixture lifecycle. B/C contracts already present, verify actual T3 status and authority before any launch. |
| P1-B | TRADE-01-INT and FINAL-INTEGRATION-ABC-SCI-TRADE; separate integration contracts | Accepted ABC ops, TRADE offline qualification, SCI-02 decision and accepted SCI-03 Phase A decision. One pin reconciliation, full WSL editable/wheel regression and manifest. Separate final release grant. |

Science cutoff 2026-12-10 UTC is a decision deadline, not a forced software release date. Incomplete or insufficient science defaults to NO_STRATEGY_CHANGE / RESEARCH_REQUIRED, frozen B2 retained. An eligible positive research result is not automatically production qualification. No requirement to find a profitable strategy for general software release.

## 4. Scheduling and quality

R4.3 balances substantive T3 workload across Codex/AGY-A/AGY-B. Use R5 Light for Swarm and bounded code-only B/C work; no heavy local research, no heavy-lock contention during active research. Ordinary/heavy regressions acquire the existing shared R5 lock, never bypass it. Once available prioritize Emergency A+B; sequence Sol CLIENT-01 regression and TRADE-01A with remaining jobs. Verify actual host load, availability, existing task threads, execution identity and exact baseline before launch; do not duplicate or reroute an active task. Use accepted evidence and delta QA; bounded offline corrections within exact authorized package. No repeated unchanged-source audits, new Harness, unnecessary infrastructure or extra approval ceremony.

CLIENT integration: C-INT-01 actual outbound buttons and authenticated callbacks through TRADE-01C; C-INT-02 delivery status including legitimate no-publication skips in ABC; C-INT-03 render/backend rollback during combined qualification. Do not silently equate worker tests with independent QA.

## 5. Consolidated package-level Owner authorization proposal

**Proposal ID:** PROP-NEON-SOL-V14-PRAGMATIC-EXEC-20261203
**Status:** TEMPLATE / NOT_ACTIVE. Owner approval is required for scopes not already explicitly granted; verify existing grants and do not duplicate active work.

- Option 1: authorize PKG-V13-EMERGENCY-AB-SLICE-PREP-20261203 offline preparation only, Codex High / Neon QA, exact A/B commits above, isolated branch, dual-mode regression, rollback and manifest. No host deployment.
- Option 2: authorize PKG-V14-SCI03-QUANT-STRATEGY-ML-RESEARCH-SWARM-20261203 Phase A only, R5 Light read-only report-oriented /swarm with 7-9 roles and Sol QA. Zero empirical trial burn, no repository writes, no raw protected DEV model training or parameter search, no Holdout. Phase B separately authorized.
- Option 3: OWNER-AUTH-TRADE01-OFFLINE-ABC-20261203 proposed combined grant for A/B/C, exact source bases/write sets in the trade contract and sealed task prompts. B/C may do light code work concurrently; A follows resource availability. Independent QA as above. Sol CLIENT-01 regression uses the shared lock. Existing B/C task prompt authorization references do not by themselves establish the exact Owner grant; Controller must reconcile before launch or further execution.

Owner may approve all three in one message, with bounded within-scope offline correction/retry. Actual deployment, new empirical access/enrollment, Phase B, TRADE-01-INT, final integration/release and live activation remain distinct decisions. Do not infer execution authority from this file.

## 6. Final product state and invariants

Final target (not achieved by planning): TRADE_IMPLEMENTED=TRUE, TRADE_OFFLINE_QUALIFIED=TRUE, TRADE_MODE=DISABLED, TRADE_API_KEY=NOT_CONFIGURED, LIVE_TRADING=FALSE, AUTONOMOUS_TRADING=FALSE. SIMULATION is isolated fixture-only. No real keys or exchange mutations in this development. B2 frozen, HOLDOUT locked, S9 default-off, F2-B closed, private data access limited to existing authority. M_global=19 and DSR increment=0 at last sealed R2 evidence, subject only to separately authorized counted trial transitions; no automatic changes from Swarm, code or tests. Preserve the four packages and native Hermes. Actual live readiness requires its own qualification, not implied by offline release.

## Closure and continuation (2026-12-05)

This is a historical v1.4 planning contract. P1-B e0ed3b05 accepted offline and installed, R2 INCONCLUSIVE / NO_STRATEGY_CHANGE, SCI-03 Phase A closed with amendments, trade disabled. Do not reuse old pending task grants or dispatch historical lanes. Current state: PROJECT_STATE section 25; queue section 11; future plan PRODUCT_ROADMAP sections 13-14.

## Historical plan status notice (2026-12-05)

This v1.4 master plan is retained as a historical approved planning record. Current deployment and v1.5 integration/research decisions are in [PROJECT_STATE](../../../project/PROJECT_STATE.md) section 26, [ACTIVE_QUEUE](../../../project/ACTIVE_QUEUE.md) section 12 and [PRODUCT_ROADMAP](../../../project/PRODUCT_ROADMAP.md) section 15. Original R2 closed; new H1 S01 separately enrolled and failed L2, counted M_global=20. Do not execute old pending gates based on this plan.
