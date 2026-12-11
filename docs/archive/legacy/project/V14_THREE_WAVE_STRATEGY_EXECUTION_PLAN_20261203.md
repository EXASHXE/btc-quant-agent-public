> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.4 — Three-Wave Strategy-Line Execution Plan

**Plan ID:** `PLAN-V14-THREE-WAVE-STRATEGY-20261203`  
**Planning window:** 2026-12-03 through 2026-12-10 UTC (seven-day hard closeout window)  
**Source:** Owner-supplied Neon/GPT joint planning input, synchronized 2026-12-03 08:14 UTC  
**Disposition:** `PLANNING_SYNCED / NO_NEW_DISPATCH / NO_NEW_TRIAL_AUTH`

This document consolidates the proposed Wave 1 engineering/security lanes, Wave 2 blinded feasibility and operations pre-integration, and Wave 3 separately authorized EXP-1 Stage 2A plus final release integration. It is a planning and documentation artifact, not an execution grant. The original executor requests below are preserved. Under the later Owner R4.3 revision, new and unapproved proposals must consider balanced Codex/AGY-A/AGY-B workload before contract sealing; existing authorizations are not changed.

## 1. Objective and lifecycle

Close the three-wave strategy and operations plan within the seven-day window while preserving separate engineering, scientific, operational, and release decisions. A task may move through `PLANNED → OWNER_AUTHORIZED → WORKER_DELIVERED → INDEPENDENT_QA_ACCEPTED → CONTROLLER_ACCEPTED`; do not collapse these states.

- The plan does not authorize a new T3 launch, agent dispatch, code edit, empirical run, ledger reservation, merge, installation, service operation, or release.
- Existing sealed SCI-02 Round 1 contracts and their evidence remain historical inputs. W1-A/W1-B bridge or supersede their next-step sequencing only within their own approved task contracts; do not silently rewrite prior receipts.
- Installed/main baseline remains v1.3.0 `e447fa74`. All v1.4 candidates remain isolated until the applicable integration and Owner release gates.

## 2. Directly inspected source baseline (2026-12-03 08:14 UTC)

| Lane | Branch / HEAD | Directly observed state |
|---|---|---|
| Protected development baseline | `feat/v1.2-consolidated` / `e447fa74fc82957c12659892e8c0b9c19779de36` | Clean source worktree; no main fast-forward in this sync |
| W1-A bridge base | `feat/v1.4-sci02-dev-bridge` / `a46c82cc9f41dcd107cc86306c8db63f7ace643a` | Clean merge commit; parents `66173ab` and `9632553`; merge base `afbf62d9` |
| W1-B registry base | `feat/v1.4-sci02-registry-v2` / `afbf62d9debbe8e8a1c9224eca1225903438be08` | Clean worktree at base; no W1-B implementation commit observed |
| W1-C Guardian | `feat/v1.3-guardian-p0-fix` / `2dc7373febfd938e2b037546cffaf6c09133eb1d` | Clean candidate worktree; historical gate remains 136 PASS / 3 FAIL |
| W1-C CLIENT-01 | `feat/v1.3-client01-runtime-20261203` / `a59cf916851ea77edea172eef0b5923081cfc2e2` | Clean candidate worktree; Worker-reported 373 PASS, 2 pin failures, 12 deselected |

The changed-path sets of `66173ab` and `9632553`, relative to their common base, have no intersection. The merge commit `a46c82cc` has those two commits as its parents. This verifies the merge ancestry and path disjointness only; it is not a test run or QA acceptance.

### W1-A write-set reconciliation required

The current `a46c82cc` tree differs from `afbf62d9` in nine paths. `simple_baseline.py` is an additional changed path outside the supplied W1-A exact write set. `test_v14_sci02_dev_bridge.py` is absent from the current W1-A tree. `exp0_admission.py` exists but is unchanged from the base. Before W1-A implementation/acceptance, the task contract must either remove/reconcile the extra path and add the missing test, or issue an explicit write-set amendment with rationale. Do not silently widen the write set.

No project tests were executed during this documentation synchronization. The Guardian and CLIENT-01 counts above remain inherited Worker-reported results pending their named independent reviews.
## 3. Wave 1 — Parallel engineering and safety clearance

Three isolated lanes run in parallel. Their source write sets are intended to be mutually exclusive. Preserve one writer per path and keep shared release pins/read-only contracts untouched until an authorized integration task.

### W1-A — `PKG-V14-SCI02-DEV-BRIDGE`

- **Purpose:** Close the research bridge in one bounded package: A1 multi-horizon 4H/1H/15m, as-of semantics and RH-1/2/3; A2 `EXP0_DEV_STAGE2A_V1`, independent trust key and grace policy; A3 `PURE_RANGE` / `DRIFTING_RANGE`; A5 `SignedExp1Replay` with an independent signature domain and validator.
- **Base:** merge `66173ab` + `9632553` on `afbf62d9`; current assembled merge candidate `a46c82cc` on `feat/v1.4-sci02-dev-bridge`.
- **Declared source write set:** `exp0_admission.py`, `exp0_causal_adapter.py`, `funnel_auditor.py`, `exit_contract.py`, `multi_horizon_replay.py`, `attribution_diagnostics.py` under `packages/quant_research/src/quant_research/`.
- **Declared test write set:** `test_v13_exp0_causal_adapter.py`, `test_v14_sci02a_funnel_router.py`, `test_v14_sci02c_exit_portfolio_attribution.py`, `test_v14_sci02_dev_bridge.py` under `tests/phase02/`.
- **Acceptance:** all 156 legacy tests pass, plus new negative/boundary tests; verify independent trust/signature domains, causal as-of handling, grace-policy boundaries and fail-closed behavior. Report exact commands and counts.
- **Requested route:** T3 Codex Sol (`gpt-6.2-sol`, requested High/Max); Neon WEB independent QA. Requested effort is not provider-attested execution metadata.
- **Observed state:** base merge assembled at `a46c82cc`; bridge implementation, 156-test gate and independent QA are not verified by this sync.

### W1-B — `PKG-V14-SCI02-REGISTRY-AND-ADDENDUM`

- **Purpose:** deliver `QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2` with duplicate prevention, atomic reservation and `M_global=19` as the unchanged starting base; synchronize `docs/RESEARCH_REGISTRY.md`; append `SCI02B_CONVERGENCE_ADDENDUM_R2.md` locking A3/A4/A6/A7 and the two-envelope binding.
- **Immutable input:** original `567aa5d1` remains immutable; R2 is append-only and must carry its own SHA-256 evidence.
- **Declared write set:** `packages/quant_research/src/quant_research/registry.py`; `tests/phase02/test_v14_global_research_registry_v2.py`; `docs/RESEARCH_REGISTRY.md`; the specified SCI-02B evidence addendum and its SHA-256 record.
- **Requested route:** T3 AGY-B (`gemini-4-neon`, requested High/XHigh); Sol WEB independent QA. Requested effort is not provider-attested execution metadata.
- **Observed state:** isolated branch/worktree exists at `afbf62d9`; no W1-B implementation commit was observed in this sync.
- **Contract alignment:** W1-B's preregistered A3 definition must exactly match W1-A's `PURE_RANGE` / `DRIFTING_RANGE` implementation contract. The ledger V2 is a trial-accounting mechanism; it does not replace or mutate `configs/research_registry.json`, the machine-readable Runtime qualification authority.
### W1-C — `PKG-V13-OPS-GUARDIAN-CLIENT-CLEAR`

- **Purpose:** clear the Guardian P0 regression/rollback issues and independently review CLIENT-01 runtime integration. W1-C is disjoint from `quant_research` and does not change the W1-A/W1-B research write sets.
- **Guardian route:** Neon WEB performs read-only audit of `2dc7373`. The known gate is 136 PASS / 3 FAIL, with 22 new regressions reported passing. Confirm whether the remaining failures are exactly the three legacy assertions/source pins. Only then prepare one bounded correction and verify v2→v1 cache rollback. A code patch is a separate exact write scope; do not infer permission from the read-only audit.
- **CLIENT-01 route:** Sol WEB independently reviews `a59cf916`. The current Worker report is 373 PASS, 2 pin failures, 12 deselected; this is not a full dual-mode release gate. If a Codex patch is needed, define a separate bounded write set and QA route.
- **Acceptance:** exact source custody, no unexpected write paths, all relevant regression/pin checks green, explicit v2→v1 rollback evidence, and no weakening of fail-closed Guardian behavior or CLIENT-01 production-default-off boundaries.

### Wave 1 closeout

1. W1-A and W1-B each pass their own independent opposite-family QA against exact final HEADs and evidence seals.
2. Only then perform the zero-conflict merge into `v14-sci02-r2-ready`, with a single consolidated cross-contract acceptance record covering the shared A3 semantics, two-envelope binding, ledger invariants, source pins and combined tests.
3. Do not create a separate Phase 4 set of three documents; record cross-contract acceptance in the combined closeout and canonical state/queue.
4. W1-C is an operations clearance lane. It is a prerequisite to W2-B, not an automatic merge into the W1-A/W1-B research candidate.

## 4. Wave 2 — Blinded feasibility and operations pre-integration

### W2-A — `PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT`

- **Purpose:** combine Gate R1 + R2 as one outcome-blind feasibility audit. Required counters: zero return/yield reads, zero trial consumption, and `M_global=19` unchanged.
- **Data and isolation:** use signed `EXP0_DEV_STAGE2A_V1` on public DEV data for BTC/ETH/SOL only; Holdout remains physically isolated and is not accessed.
- **Analysis:** native 4H/1H/15m funnel versus 4H control; RH-1/2/3 diagnostics; blind execution counts, coverage, censoring, signal arrival rate `lambda`, measured mean holding time `h_bar`, and cross-symbol design-effect `DEFF` feasibility.
- **Prerequisites:** Wave 1 acceptance and one explicit Owner authorization for this public DEV blind run. The W1-A trust-key/grace-policy contract and W1-B envelope/ledger semantics must be accepted first.
- **Deliverables:** `GATE_R1R2_BLINDED_FEASIBILITY_REPORT.md` plus machine-readable JSON/CSV with exact data window, partitions, signatures, counters and diagnostics.
- **Decision/stop rule:** if feasible, proceed to the separately gated Wave 3 decision. If swing starvation is demonstrated, allow at most one pre-outcome RH-1 structural switch and one R1/R2 rerun. If still insufficient, stop as `INCONCLUSIVE`; no trial is consumed and no outcome is opened.

### W2-B — `PKG-V13-ABC-OPS-INTEGRATION-PREP`

- **Purpose:** prepare offline A+B+C operations pre-integration from `afbf62d9`, the Guardian P0 candidate after W1-C clearance, and CLIENT-01 after Sol acceptance.
- **Scope:** reconcile shared source pins, unify approved paths, run offline dual-mode regression, verify release identity and rollback. No host installation or live operation is implied.
- **Prerequisites:** W1-C Guardian and CLIENT-01 independent QA accepted, plus exact Owner authorization for the integration task.
- **Deliverable:** a clean pre-release candidate branch with exact parent lineage, changed paths, pin map, test/manifest evidence and rollback instructions.
- **Emergency route:** if a verified Guardian protection blind spot requires accelerated action, A+B may be evaluated as a separate release slice. This is a decision path, not an automatic deployment or permission to bypass release QA.
## 5. Wave 3 — Separately authorized EXP-1 and final integration

### W3-A — `PKG-V14-GATE-R3-EXP1-STAGE2A`

- **Purpose:** execute the signed EXP-1 Stage 2A empirical run only after W2 feasibility is sufficient.
- **Prerequisites:** W2-A passes its feasibility decision and the Owner issues a separate Gate R3 authorization. W1-B must provide the accepted atomic trial ledger and two-envelope binding.
- **Trial accounting:** atomically reserve `S2-EXP1-S01..S03` (+3), moving `M_global` from 19 to 22 only after successful reservation. A failed or duplicate reservation must not partially consume the slots.
- **Signed envelopes:** bind `EXP1_NATIVE_96H` and `EXP1_CONTROLLED_120H` exactly as locked by the accepted R2 addendum.
- **Evaluation:** `BAR_MODELED_REPLAY`; `1x / 1.5x / 2x`; all-taker; `+5m` delay; portfolio panel; and LOSO attribution. Report modeled replay separately from observed execution-cost evidence.
- **Decision:** use the four-branch decision matrix. The supplied plan names `NO_STRATEGY_CHANGE`, `SHADOW_ONLY_RETENTION_ONLY`, and at most `SHADOW_ONLY` with minimal registration, but does not name the fourth branch. The fourth branch must be explicitly defined in the sealed W3-A contract before Gate R3; do not infer it.
- **Hard boundary:** no automatic strategy promotion, production eligibility, S9 activation, Holdout access, or trade enablement. The maximum positive outcome is the explicitly permitted shadow-only disposition.

### W3-B — `FINAL-INTEGRATION-ABC-SCI`

- **Purpose:** combine the W2-B operations candidate with the W3-A decision, or use the Day-7 timeout default `NO_STRATEGY_CHANGE` if the empirical decision is not complete by the hard cutoff.
- **Qualification:** run the complete native WSL dual-mode suite (1,300+ expected coverage) and produce/verify `release_manifest.json` against the exact final candidate.
- **Authorization:** final merge/release requires the Owner's separate final release authorization. W3-A's research result is not itself a release grant.
- **Timebox:** hard cutoff `2026-12-10 UTC`. Research that is incomplete at cutoff continues offline and does not block an otherwise independently qualified operations release.
- **Non-inference:** Day-7 `NO_STRATEGY_CHANGE` means no strategy change; it does not waive Guardian, CLIENT-01, regression, manifest, rollback, or Owner release gates, and it does not declare G3 daily-use readiness.

## 6. Cross-wave invariants

- Frozen B2 remains the control and rollback reference; Study 1 and the existing EXP-3 identity remain unchanged unless a pre-outcome amendment is separately accepted.
- `M_global=19`, DSR increment `0`, F2-B closed, and Holdout locked remain the current state until a separately authorized and successfully reserved Gate R3 enrollment changes the ledger.
- W2-A is outcome-blind: zero return reads, zero trial consumption, no Holdout access, no strategy threshold tuning.
- W3-A is a new, separately authorized EXP-1 Stage 2A enrollment; it does not reopen F2-B.
- `TRADE=DISABLED`, `S9=DEFAULT_OFF`; no automatic promotion or runtime strategy activation.
- Engineering qualification, advisory eligibility, economic qualification, G3 daily-use qualification, and release acceptance remain distinct.
- The installed v1.3.0 `e447fa74` baseline is unchanged until a separately authorized final release.
- Requested model/effort values are routing requests. Record provider-reported execution identity separately; use `UNKNOWN` if unavailable.

## 7. Open contract checks before execution

1. Reconcile the W1-A extra `simple_baseline.py` change, missing `test_v14_sci02_dev_bridge.py`, and unchanged `exp0_admission.py` against the declared exact write set.
2. Make W1-A A3 (`PURE_RANGE` / `DRIFTING_RANGE`) and W1-B preregistered A3 one identical versioned definition; no implementation/protocol drift.
3. Define the fourth W3-A decision branch before Gate R3 authorization.
4. Bind exact DEV partitions, time window, signature/key identifiers, as-of rules, grace-policy behavior and output schemas in W1/W2 task contracts; do not place secret key material in repository documentation.
5. Bind W2-B's exact parent commits, shared pin reconciliation, dual-mode test command, manifest identity and rollback target before integration.
6. Ensure all W1/W2/W3 task contracts name the accountable Controller, executor, independent reviewer, worktree, exact write set, resource class, evidence outputs and stop conditions.

## 8. Completion definition

| Gate | Completion condition |
|---|---|
| Wave 1 | W1-A and W1-B independently accepted; cross-contract closeout recorded; W1-C Guardian and CLIENT-01 reviews closed within their bounded scopes |
| Wave 2 | W2-A outcome-blind feasibility decision and W2-B clean offline operations candidate both delivered and reviewed |
| Wave 3 | W3-A has an authorized, ledger-accounted decision or the Day-7 default is recorded; W3-B passes full dual-mode WSL and manifest checks with final Owner release authorization |

**This plan is synchronized as planning only.** No task was dispatched, no source code or runtime configuration was changed, no test was run, no trial was reserved, no branch was merged, and no release was authorized by this documentation update.

## 9. Current execution checkpoint and protocol reconciliation (2026-12-03 12:14 UTC)

This section supersedes initial planning statuses and open checks in sections 2, 7 and 8. W1-A 43e77cc (152 reported tests in six sealed suites) and W1-B 0dfd693 (94 reported) have accepted-by-reference correction scopes and merged at c147e39. W1-A's task delta is measured relative to a46c82cc, not afbf62d9. W1.5 projector 0afbf60 (251 reported) is accepted by reference in the W2 contract. W2-A first single-use attempt ended at Stage 0 HOLD_DATA_SCHEMA_MISMATCH due to archived funding offsets +1..16 ms; no admitted tape, no R1/R2 or RH-1 switch. W1.5B 2772cbe (261 reported) permits DEV-only 0..60000 ms positive jitter while retaining exact raw timestamps and nominal-slot conservation. Independent QA plus a fresh W2 authorization is required before blind recovery. Guardian 6a0259c 139/139 reported, QA and rollback gate remain; C a59cf916 QA not reverified.

The verified SCI02B_CONVERGENCE_ADDENDUM_R2.md (digest 17640268bcab6136e1f85e936dae0d703b73968a90ab58a09002177559f2fdd2) resolves the fourth-branch question: EMERGENCY_AB_PREEMPTION, NO_STRATEGY_CHANGE, SHADOW_ONLY_RETENTION_ONLY, MINIMAL_SHADOW_IMPLEMENTATION_STAGE2B_PREP. Maximum SHADOW_ONLY. V2 storage revision 3 distinguishes RESERVED capacity from counted ACCESS_GRANTED/COMPLETED trials: three reservations raise reserved_upper_bound to 22, not global_trial_count until the three access transitions. Both counts remain 19 in W2 evidence. No R3 authorization. The 2026-12-10 UTC cutoff, separate release grants, existing R5 lock and R4.3 balanced routing remain unchanged.

## 10. Four-lane roadmap refinement (2026-12-03 21:25 UTC+08:00, Owner-supplied Neon plan)

This current sequencing supersedes earlier next-step descriptions in sections 3-9 without rewriting historical evidence. Canonical status is PROJECT_STATE section 22 and ACTIVE_QUEUE section 7. The existing TRADE-01 contract is [TRADE_EXECUTION_CONTRACT](../../../architecture/TRADE_EXECUTION_CONTRACT.md).

- P0-A: A afbf62d9 + B 6a0259c1 offline integration, cache v2-to-v1 rollback verification, release qualification, separate Owner deployment. Prior Guardian failures 31/120 (25.83%); emergency slice does not depend on EXP-1 or TRADE-01.
- P0-B: Wave 2 R2 (2772cbe) reported 5/7 admitted at 21:25; final report not yet observed. Neon independent anti-leakage/conservation QA plus Sol statistical co-review. Feasible -> separate Gate R3 +3 slot grant, count on actual access; swing starvation -> at most one permitted outcome-free RH-1 rerun; insufficient or 2026-12-10 UTC -> NO_STRATEGY_CHANGE for release.
- P1-A: one Sol CLIENT-01 a59cf916 targeted regression after R5 lock release, no rewrite. Then one Owner package-level grant for three disjoint offline lanes: TRADE-01A Codex High/Neon QA (Transport/FixtureExchange); TRADE-01B AGY-A High/Sol QA (Core planner, Bridge SQLite coordinator); TRADE-01C AGY-B High/Sol QA (CLIENT-01 V4, C-INT-01 buttons, native Hermes NL drafting). Existing typed interfaces and exact write sets apply. No live keys/calls; DISABLED release default.
- P1-B: TRADE-01-INT and FINAL-INTEGRATION-ABC-SCI-TRADE. Integrate accepted ABC operations, offline-qualified TRADE-01 and science decision or NO_STRATEGY_CHANGE; one pin reconciliation, full native WSL dual-mode gate and release manifest; separate final Owner release decision. Target TRADE_IMPLEMENTED=TRUE and TRADE_OFFLINE_QUALIFIED=TRUE while TRADE_MODE=DISABLED, TRADE_API_KEY=NOT_CONFIGURED, LIVE_TRADING=FALSE, AUTONOMOUS_TRADING=FALSE. Actual live activation after release is a separate product decision.

R4.3 balanced workload, mandatory ROLE_AND_DELIVERABLE_CONTRACT section 3.1 proportional governance, native Hermes and four-package architecture remain controlling. Use minimal necessary package-level contracts; no extra approval stages or repeated audits. All proposed operations remain subject to their actual authorization. No new task dispatch by this sync.

## 11. Final master sequencing overlay

Use [Final Master Blueprint](V14_MASTER_FINAL_PLAN_20261203.md) for five-lane sequencing and [SCI-03 contract](../architecture/SCI03_SWARM_EXECUTION_CONTRACT.md) for the new research workshop. Earlier task history, exact contracts, scientific criteria and accounting remain intact. Current status is PROJECT_STATE section 23 and ACTIVE_QUEUE section 8. This overlay grants no execution authority.

## Closure and continuation (2026-12-05)

This is a historical v1.4 planning contract. P1-B e0ed3b05 accepted offline and installed, R2 INCONCLUSIVE / NO_STRATEGY_CHANGE, SCI-03 Phase A closed with amendments, trade disabled. Do not reuse old pending task grants or dispatch historical lanes. Current state: PROJECT_STATE section 25; queue section 11; future plan PRODUCT_ROADMAP sections 13-14.

## Historical plan status notice (2026-12-05)

The original three-arm R2 path closed INCONCLUSIVE / NO_STRATEGY_CHANGE. A distinct reduced H1 study later enrolled S01 only; S01 L2 FAIL, S02 L1 INCONCLUSIVE, S03 not enrolled. Current M_global=20, cumulative DSR_INCREMENT=+1, Holdout locked. Refer to [PROJECT_STATE](../../../project/PROJECT_STATE.md) section 26 and [ACTIVE_QUEUE](../../../project/ACTIVE_QUEUE.md) section 12; no authority to reopen the original three-wave gate.
