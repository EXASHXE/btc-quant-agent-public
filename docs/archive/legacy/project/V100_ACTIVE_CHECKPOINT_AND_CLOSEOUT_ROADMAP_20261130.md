> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current status is superseded by docs/project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md. Do not use this snapshot to infer current execution state or authorization.

# QUANT v1.0 — Active checkpoint and closeout roadmap

Date: 2026-11-30 UTC+8  
Status: WAVE_H_MAINLINE_REALIGNMENT / RC3_OFFLINE_ACCEPTED_NOT_DEPLOYED / F2B_EXECUTION_LOCKED / A2R_LITE_PROPOSED_NOT_DISPATCHED

This is the single current project-status authority. It records accepted evidence and Owner-requested direction; it is not an execution grant. Use the [WEB Controller handoff](V100_WEB_CONTROLLER_HANDOFF_20261130.md) for accountable ownership and immediate queue state.

## 1. Product and permission baseline

- Personal, local, noncommercial trading decision support.
- Feishu bot, cards and interactions remain the only current client. PWA/native app work is deferred.
- PUBLIC_MARKET is bounded to its approved scope.
- PRIVATE_USER_DATA is locked and not enabled.
- TRADE is disabled. No trading route or key is authorized.
- S9 remains default-off. Proactive AI remains disabled pending separate closure of principal binding, memory isolation and physical upstream-budget enforcement.
- Frozen B2 remains unchanged. No strategy is promoted and no profitability claim is established.
- Symbols/timeframes remain BTCUSDT, ETHUSDT and SOLUSDT; 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## 2. Accepted evidence and current dispositions

| Lane | Evidence / source pin | Current disposition | What this does not prove |
|---|---|---|---|
| G1-C | Commit c484d3746fc6cb747e60bec014174207f576a22d; 443/443 retained tests | Offline product integration accepted | Live activation or Feishu delivery |
| G3 / RC3 | Commit c6d0ea8b79ba14b13a182a03164a2505e0239e27; 909 unique retained passes; four reproducible wheels | Offline RC3 release accepted; RC3 NOT_DEPLOYED | Production installation, service startup or runtime proof |
| A2-I PREP Run14 | 2320/2320 baseline entries; 53/53 evidence seal; inactive stage | Installation preparation accepted | Apply, service action, start or operational readiness |
| A01 / A2F2 | Neon receipt QA-RECEIPT-NEON-A01-A2F2-20261130; 5/5 seal 0be614bfbfa9e396d3cbe273ed327a2d9e690210e55e7a6279bb99c3c948db78 | Accepted only as a blocked dependency audit | Effective containment or native runtime proof |
| DOC-01 / DOC-02 | Accepted receipts in prior closeout | Closed in recorded scopes | Any broader runtime or product acceptance |
| DOC-03 / DOC-04 / DOC-05 | Neon offline-sync receipts; 3/3 seals each | Closed in recorded documentation scopes | Product/runtime acceptance |
| DOC-06 / DOC-06-R1 | Twelve-document Worker sync; four-file private handoff evidence; Neon receipt `QA-RECEIPT-NEON-DOC06R1-20261130`; DOC-06-R1 seal `d1851000cbac7bbcce088c2f00bfae98480baea46b4662282cef69f3ac8fdae5` (5/5) | Worker sync complete; DOC-06-R1 offline correction scope accepted in the recorded documentation scope; no pending Neon QA | Broader product/runtime acceptance |
| DOC-07 | Neon receipt `QA-RECEIPT-NEON-DOC07-20261130`; 14-file core set; 80/80 relative links; Sol closeout `CTRL-CLOSEOUT-SOL-DOC07-20261130` | Offline core-document consolidation accepted after bounded corrections; local documentation only | Supporting architecture body-level technical QA, Git commit/push or operational authority |
| C01-R1 | Sol receipt QA-RECEIPT-SOL-C01-R1-GATEBC-20261130; 8/8 seal | Offline Gate B/C specification accepted | Execution of its 22 scenarios, live Feishu delivery or recurrence |
| F2-B | B02-R1 protocol materialization; Batch 4 contract-pair review; B03-ISSUE artifact and Neon receipt `QA-RECEIPT-NEON-B03-ISSUE-20261130` | Contract review accepted with bounded corrections; B03-ISSUE issuance/binding accepted only as `CONTROLLER_ACCEPTED_B03_ISSUANCE_BINDING_ONLY`; actual DEV count remains HARD STOP | F2-B execution, DEV count, ledger claim or Holdout access |

### RC3 immutable release identity

- RC3 source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- Native transaction SHA-256: 10765c67f0b6f48ad67392e48522203f6d8102339dbe612e54e70fdf37df0523.
- RC2 rollback manifest SHA-256: 5a8cf812fb87b2fd1496c0ee7cf1b84f80f43023705ace9cdc9004df942a33f9.
- Four RC3 wheel hashes and the complete release manifest remain in the immutable G3 release evidence. Do not reconstruct or shorten those pins from memory.

RC3 is still NOT_DEPLOYED. A2-I PREP is not APPLY. Do not reuse Run12 release, transaction, staging or grants.

### Wave H evidence pins

- A2-I PREP Run14 SHA256SUMS: 5a56bb100d9b062e0ff8cee24d1005d07e0659d21055060907bb7012d4623f0a (53/53).
- A01/A2F2 dependency-audit SHA256SUMS: 0be614bfbfa9e396d3cbe273ed327a2d9e690210e55e7a6279bb99c3c948db78 (5/5); accepted only as CONTROLLER_ACCEPTED_SAFE_BLOCKED_DEPENDENCY_AUDIT_ONLY.
- A03 dependency-closure SHA256SUMS: e04a38cda602198fa4d18f659836476720c356e98ac3fd003d386a740deb52ec.
- A04-R1 synthetic validation SHA256SUMS: ba97635fdbc93ca23dc4a157c45d9e598d6d2f6693e548ffc7217e5ac9edb963.
- F2-B B02-R1 protocol materialization seal: 093c6b57407eabd8e7bad4c644a4acc831af75891aede3a5d95ac88ded7caa17.
- F2-B B03-ISSUE manifest seal: 816c69da935b8b408a38ea2db36deef53132ea484598a16efe2cdd52d46ab4cf (3/3); EXTERNAL_APPROVAL.json SHA-256: 1af03828f9c62abfbfe3c07e06f470eea335e3388b1e0fc4695adc6c142379a3; Neon receipt `QA-RECEIPT-NEON-B03-ISSUE-20261130` disposition `CONTROLLER_ACCEPTED_B03_ISSUANCE_BINDING_ONLY`. This records artifact issuance/binding only and does not authorize F2-B execution or real DEV counting.

## 3. Mainline realignment — Owner-requested 2026-11-30

The project is retiring the custom test-harness route for the one-time Hermes plugin-load check.

### P2-H / custom C and seccomp disposition

- P2-H design contract: Neon peer review disposition ACCEPTED_WITH_BOUNDED_CORRECTIONS.
- P2-H design delivery: BLOCKED_WITH_EVIDENCE; INPUTS.json reported BLOCKED/INCOMPLETE across six unresolved static-closure classes. This is not an executable design or runtime pass.
- A04-R1 and prior A01/A03/A04 evidence remain immutable historical evidence. Do not delete, rewrite or relabel synthetic evidence as actual Hermes proof.
- P2H-A1, P2H-A2 and P2H-A3 are interrupted and archived. Their interruption is not a successful audit or an execution result.
- No further custom freestanding C launcher, hand-written seccomp BPF, pivot_root bootstrap, exhaustive CPython 3.14.9/glibc file closure or native libsystemd transport implementation is in the active plan.
- The native sd_journal_send subtest is not a blocker for the personal one-time smoke test. Use captured stdout/stderr and bounded private test logs. This does not establish host-wide log-forwarding behavior or production observability.
- The A01 systemd lifecycle observations remain historical evidence. Revisit only the specific service-lifecycle facts that are material to a separately authorized production service operation.

### A2-R-LITE — proposed bounded replacement

Purpose: one isolated, one-time pre-deployment run of hermes gateway run to confirm that the pinned RC3 quant-s5 plugin loads and registers, without access to real credentials, research databases or external networks.

Minimum contract:

1. Use a fresh, non-secret temporary HERMES_HOME and HOME. Create only the minimal test configuration required to reach plugin loading.
2. Launch under a dedicated non-root identity. The test process must not run as root.
3. Use env -i with a short explicit allowlist for PATH, HOME, HERMES_HOME, TMPDIR and only the runtime variables demonstrated to be necessary. Do not inherit provider, Feishu, proxy or account credentials.
4. Stage only the exact RC3 quant-s5 plugin payload and required read-only Hermes runtime files. Verify the plugin payload against the frozen RC3 release pins before launch.
5. Do not mount or expose <PRIVATE_LOCAL_PATH>, real credential stores, production config, quant research databases, DEV, Holdout, production ledger, unrelated workspace paths or host IPC sockets (for example DBus, Docker, journal and proxy sockets). Only test-private sockets may be exposed if the pinned startup path demonstrably requires them. The process must be unable to read them through its effective filesystem permissions and namespace policy.
6. Create a standard Linux network namespace. If the Gateway requires loopback, bring lo UP using standard setup tools before dropping setup capabilities; verify lo is the only interface, 127.0.0.1/8 is configured, and there are no non-loopback interfaces, default/external routes or DNS path. The Hermes process itself receives no CAP_NET_ADMIN.
7. Prefer a verified systemd transient service with only supported controls needed for this test: PrivateNetwork=yes, PrivateTmp=yes, ProtectHome=yes, ProtectSystem=strict, explicit InaccessiblePaths for secret/database/workspace roots, ReadWritePaths limited to the temporary test directory, NoNewPrivileges=yes, an empty CapabilityBoundingSet and stdout/stderr captured directly. Verify each property in the effective unit before launch. An unshare fallback must also establish a mount namespace with explicit hidden/bind paths and privilege drop. If the effective filesystem boundary cannot be demonstrated, HOLD. No custom C launcher or custom seccomp policy.
8. Close inherited descriptors other than the explicitly required standard streams. Capture stdout/stderr directly to the invoking session or a bounded private test log; do not depend on sd_journal_send.
9. Run exactly once, with a bounded timeout and no automatic restart, reconnect, retry or background continuation. A failed or interrupted attempt is preserved as failed/unknown; no automatic replay.
10. Verify plugin load and registration from the actual Hermes startup path, exit status, process identity, allowed filesystem/network boundary and before/after temporary-directory state. Record environment variable names, not secret values.

A2-R-LITE is a pre-deployment smoke test, not a hostile-code sandbox, multi-tenant boundary, production egress policy or production runtime authorization. It replaces the former custom A2-R/P2-H test-harness direction only for this one-time isolated plugin smoke test. Any later production startup/runtime proof must be a separately named and authorized task; it cannot reuse A2-R-LITE as production evidence. If Hermes cannot reach plugin registration with a minimal non-secret configuration, return BLOCKED_WITH_EVIDENCE. Never inject real credentials or relax the isolation to force a PASS.

### Sequencing and separate permissions

~~~mermaid
flowchart TD
  G3[RC3 offline accepted] --> PREP[A2-I PREP accepted]
  PREP --> LITE[A2-R-LITE design and one-shot isolated smoke test]
  LITE --> APPLY[A2-I APPLY: separate Owner authorization]
  APPLY --> STOP[Gateway remains stopped unless exact apply contract authorizes otherwise]
  STOP --> START[Separate production start and runtime proof decision]
  START --> GB[Gate B: separate Owner authorization]
  GB --> GC[Gate C: separate Owner authorization]
  F2P[F2-B preparation and contract corrections] --> F2A[Separate Owner single-count authorization]
  F2A --> F2X[One F2-B execution under exclusive heavy lock]
~~~

A2-R-LITE passing does not itself authorize A2-I APPLY or production service startup. A2-I APPLY retains fresh drift checks, distinct Apply/Rollback grants and the existing bounded transaction window. The apply contract must state whether the gateway remains stopped; this checkpoint does not silently grant a start. Any production start/runtime proof and Gate B/C remain separately scoped and Owner-authorized.

F2-B contract/prerequisite preparation and A2-R-LITE static design/preflight may proceed in parallel when their write sets are disjoint (both R5 Light). A2-R-LITE design/preflight is R5 Light. Its actual one-shot Gateway run is R5 Ordinary and must use the existing shared heavy-task lock; do not overlap it with the F2-B count or another heavy workload.

## 4. F2-B — QRKP single-use blind audit

- Frozen F2-G source commit: 1090dbae0dcf7b935bf8e92524f29e15c0a1f4ba.
- B02-R1 protocol materialization is accepted offline only. Raw protocol SHA-256: 9685ea907aa1d174d01be4391510546df069fbc50616b30826e0ac7ab50e673a.
- Canonical protocol digest: d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76.
- Batch 4 contract-pair review: ACCEPTED_WITH_BOUNDED_CORRECTIONS.
- Use --output-json only. Omit --output-markdown because the optional renderer has a confirmed key mismatch and is not the canonical output.
- Before acquiring the heavy lock, verify the actual quant-research executable and interpreter/import origin resolve to the frozen F2-G worktree/package at the exact commit above. A stale PATH executable is a hard stop.
- The F2-B prompt must resolve the Batch 4 resource-profile ambiguity explicitly. Do not infer a SwapFree threshold or silently choose R5 Ordinary/Critical.
- B03-ISSUE external approval artifact has been issued; its issuance/binding was accepted only as `CONTROLLER_ACCEPTED_B03_ISSUANCE_BINDING_ONLY` (Neon receipt `QA-RECEIPT-NEON-B03-ISSUE-20261130`; EXTERNAL_APPROVAL.json SHA-256 `1af03828f9c62abfbfe3c07e06f470eea335e3388b1e0fc4695adc6c142379a`). This does not authorize an F2-B invocation or real DEV count; separate Owner single-count execution authorization remains required.
- A separate explicit Owner authorization must name the exact task, one invocation, canonical digest, executor AGY-B Neon High, and real DEV counting scope.
- The existing atomic single-use ledger claim, O_EXCL/no-follow behavior, FAILED_LOCKED preservation and zero-retry rule remain mandatory. A consumed or FAILED_LOCKED claim cannot be bypassed with a new authorization or retry without a new explicit Owner and independent Controller decision.
- No Holdout access, no extra trial, no strategy promotion and no TRADE.

Current flags: F2B_REAL_DEV_COUNT_NOT_AUTHORIZED; F2B_EXECUTION_NOT_RUN; M_global=19; DSR increment=0; HOLDOUT_LOCKED.

## 5. Research and product state

- C01-R1: 22 Gate B/C scenarios are specification-only and have not been executed.
- Gate B is the first separately authorized Field acceptance; Gate C is separately authorized recurrence. Neither is enabled by this document.
- H03/H04 remain deferred.
- No actual DEV count, Holdout access, new outcomes, new trials, DSR increment or strategy promotion.
- Frozen B2 and physical Outbox identity remain unchanged.

## 6. Current next-action register

| Priority | Work | State | Next valid action |
|---|---|---|---|
| 1 | F2-B | Contract reviewed; execution HARD STOP | Resolve bounded corrections and all prerequisites; obtain separate Owner single-count authorization |
| 2 | A2-R-LITE | Owner-requested direction; no execution prompt or dispatch | Finalize exact one-shot contract, Sol/Neon cross-review, then separate Owner authorization |
| 3 | A2-I APPLY | Locked | Only after A2-R-LITE acceptance and a separate exact apply/rollback authorization |
| 4 | Production startup/runtime proof | Not authorized | Define the exact service-start scope and evidence before any start |
| 5 | Gate B / Gate C | Specification only | Separate Owner authorization after accepted runtime baseline |
| 6 | DOC-06 / DOC-06-R1 | Worker sync complete; DOC-06-R1 offline correction scope accepted (Neon receipt `QA-RECEIPT-NEON-DOC06R1-20261130`; 5/5 seal) | No pending Neon QA in the recorded documentation scope |
| 7 | DOC-07 | Neon QA accepted with bounded corrections; Sol Controller closeout `CTRL-CLOSEOUT-SOL-DOC07-20261130` issued | Offline core-document scope closed; Git commit/push requires separate Owner authorization |

## 7. Global hard gates

PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled; S9 default-off; proactive AI disabled; HOLDOUT_LOCKED; M_global=19; DSR increment=0; no candidate promoted. Documentation, peer review, a design contract or an evidence hash never grants runtime, data, external-call or trading permission.

[Historical snapshots remain in their original dated files. This document is the sole active status authority.]
