> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Current checkpoint and closeout roadmap

> **Current new-chat handoff:** [WEB Controller handoff and gate register](V100_WEB_CONTROLLER_HANDOFF_20261130.md). DOC-01 through DOC-05 are closed/accepted in their scoped offline/documentation dispositions. A01/A2F2 blocked dependency audit is independently accepted only; DOC-06 Worker sync is complete and awaits Neon QA. B02-R1 protocol materialization and C01-R1 Gate B/C specification are accepted offline only. Batch 2 RUNNING entries are historical dispatch readbacks, not live status. No fresh service state or operational grant is asserted.
Date: 2026-11-30 UTC+8 | WAVE_H_BATCH1_CLOSED_WITH_RUNTIME_BLOCKERS / DOC06_WORKER_DELIVERED_QA_PENDING / RC3_NOT_DEPLOYED / ACTUAL_CONTAINMENT_OPEN / NATIVE_PROOF_NOT_RUN / OPERATIONAL_GATES_LOCKED

Current status authority; older Wave D checkpoint, roadmap and dispatch register are historical. No auto-dispatch. This docs-only sync records prior scoped Controller dispositions and T3 evidence, not a new test run or operational grant. Exact private T3 IDs, paths to private records and raw logs stay outside public docs.

## Current Authoritative Checkpoint / Active Wave H checkpoint — 2026-11-30
Wave G product integration and offline release CLOSED. RC3 source c6d0ea8b79ba14b13a182a03164a2505e0239e27 is accepted offline only and NOT_DEPLOYED (909 unique retained passes; four reproducible wheels). DOC-01/DOC-02 are closed; A2-I PREP Run14 is accepted (2320/2320 baseline entries, inactive RC3 stage, zero grants). A01/A2F2 is independently accepted only as a blocked dependency audit under QA-RECEIPT-NEON-A01-A2F2-20261130; actual containment remains OPEN and actual RC3 native runtime proof remains NOT_RUN. DOC-03/04/05 have independent Neon offline-sync acceptance; DOC-06 Worker synchronization is complete across the exact twelve-document write set and awaits independent Neon QA. B01 non-executable approval preparation, B02-R1 offline protocol materialization and C01-R1 offline Gate B/C specification are accepted only in those scopes. This checkpoint records scoped receipts, not live run status, runtime readiness, external approval or operational authority. Original Worker dispositions remain immutable.

| Lane | Exact source and evidence | Scoped disposition |
|---|---|---|
| G1-C Run2 | c484d3746fc6cb747e60bec014174207f576a22d; 443/443 retained tests; exact seven paths; 38/38 seal | CONTROLLER_ACCEPTED_OFFLINE_PRODUCT_INTEGRATION. G1-F01 closed offline; S9 default-off and operational activation separately gated. |
| G3 RC3 | c6d0ea8b79ba14b13a182a03164a2505e0239e27; parent c484d3746fc6cb747e60bec014174207f576a22d; tree c67460a8b41f8a516eeb0674eb498b87a2a4521f | Exact 16 paths; four reproducible RC3 wheels; 909 unique retained passes. Offline accepted; NOT_DEPLOYED. |
| A2-I PREP Run14 | TASK-WAVEH-A2I-RC3-INSTALL-PREPARATION-20261129; 2320/2320 baseline entries, four staged wheels, 18 approved assets, 53/53 seal | CONTROLLER_ACCEPTED_RC3_INSTALLATION_PREPARATION; inactive stage, zero grants and zero service actions. |
| A01 / A2F2 | QA-RECEIPT-NEON-A01-A2F2-20261130; 5/5 seal 0be614bfbfa9e396d3cbe273ed327a2d9e690210e55e7a6279bb99c3c948db78 | CONTROLLER_ACCEPTED_SAFE_BLOCKED_DEPENDENCY_AUDIT_ONLY; actual containment OPEN, native proof NOT_RUN. |
| DOC-01 / DOC-02 | QA-RECEIPT-NEON-DOC02-AND-A2I-RUN14-20261129; DOC-02 6/6 seal | Independently accepted and closed in recorded scopes. |
| DOC-03 / DOC-04 / DOC-05 | QA-RECEIPT-NEON-DOC03-CURRENT-SYNC-20261130 / QA-RECEIPT-NEON-DOC04-WEB-HANDOFF-20261130 / QA-RECEIPT-NEON-DOC05-20261130; seals 32a37430e1f83beb480c0fae080dea1e29dd953b04566f5ac0b5d719edebdd71 / 211939b2f7bf2e3510ae4f2d0edfb6cb9ecfd3ef717b219f601b762ae4acb8da / 6b74f7d57c4eac49f010f90327584e5c08277d102c54ddee691686458cc694bd | CONTROLLER_ACCEPTED_OFFLINE_DOCUMENTATION_SYNC; 3/3 each. |
| DOC-06 | TASK-WAVEH-DOC06-BATCH1-CONSOLIDATED-SYNC-20261130; twelve-document write set | Worker sync complete; four-file private handoff evidence with 3/3 payload seal; READY_FOR_INDEPENDENT_NEON_WEB_QA_DOC06. Not self-accepted. |
| F2-B B01 / B02-R1 | QA-RECEIPT-NEON-B01-F2B-APPROVAL-PREP-20261130; QA-RECEIPT-NEON-B02-AND-B02R1-PROTOCOL-MATERIALIZATION-20261130 | B01 non-executable approval preparation accepted. B02 superseded and retained for provenance. B02-R1 accepted for offline protocol materialization only; raw LOCKED_PROTOCOL SHA-256 9685ea907aa1d174d01be4391510546df069fbc50616b30826e0ac7ab50e673a; canonical digest d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76. Executed model GPT-6.2 Sol; executed effort UNKNOWN. No external approval, actual DEV count or Holdout access. |
| C01-R1 | QA-RECEIPT-SOL-C01-R1-GATEBC-20261130; 8/8 seal 8b2f46c4f4cc4664cf7951c320f94c6bda09750247abaa28bff98c6c98b517ab | Offline Gate B/C specification accepted; F01-F06 closed and A01 lifecycle consistency PASS in specification; 22 scenarios zero executed. Original Sol C01-R1 QA receipt is preserved verbatim as supplied historical evidence in SOL_C01_R1_SUPPLIED_QA_RECEIPT.json; RECOVERED_FORMAT_ONLY_NO_NEW_QA; NO_NEW_QA (no new QA event). |
| QRKP | M_global=19; DSR increment=0 | No outcomes, new trials, Holdout, actual count or strategy promotion. |

## RC3 immutable release pins
| Artifact | SHA-256 |
|---|---|
| Release SHA256SUMS (10/10) | 01b97ea82a3c762fbfa6e2c1c87eeda97d8ce60f8d3e10379436bc393e028760 |
| G3 evidence SHA256SUMS (198/198) | a821efcdde3f085473ffda7190e2a1238e0c52a50ff5259e46a90cbafdac31ec |
| RC3 manifest | 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638 |
| Native transaction | 10765c67f0b6f48ad67392e48522203f6d8102339dbe612e54e70fdf37df0523 |
| Observed RC2 rollback manifest | 5a8cf812fb87b2fd1496c0ee7cf1b84f80f43023705ace9cdc9004df942a33f9 |
| Previous managed | d29a34e57e475bb1a63340b634e4cea586c8398308079567d58c8987af63adb9 |
| New managed | ce6377191c92bd864205e1a2e2f363ea2ac3988df992eb9c2e877b953aa00076 |
| Pinned dual-version helper | 451da1448169d033906bbcc27f61f6c909745118a65477ffdb297ba005c7da99 |
| quant_agent_bridge-1.0.0rc3-py3-none-any.whl | 8bc451df226baf2d8d1c044f711535c3f9c204001fe71f4eb111e9f285c88027 |
| quant_core-1.0.0rc3-py3-none-any.whl | bb6c162a70bd535cf9e7df32af5d47ac77c7e3d2a60e4bf19fbcfc206bfa4392 |
| quant_research-1.0.0rc3-py3-none-any.whl | 308f81f57954fd64f130d2c07aa2509f333308288fd14b387dbe27633a5a5d78 |
| quant_transport-1.0.0rc3-py3-none-any.whl | 09d16b03c425f88bddda7998df64cf5c6770178299af79a78f48d0c844fde0c8 |

Same pinned helper outside both exchanged venvs. Synthetic native reversal verified 2320 observed inventory entries, 176 old package pins and five managed assets; no intermediate RC2 deployment required. Old observed plugin lacks native startup witness: rollback byte identity is not restored loaded runtime proof. Do not reuse Run12 release, transaction, staging or grants. Fresh drift validation and genuine transaction-specific approval/rollback coverage required. Exact private release/evidence/staging paths and T3 thread are retained in private DOC-02 receipt.

## A01 / A2F2 dependency-audit status and acceptance boundary
- A01 evidence seal (5/5): 0be614bfbfa9e396d3cbe273ed327a2d9e690210e55e7a6279bb99c3c948db78. Neon accepted only CONTROLLER_ACCEPTED_SAFE_BLOCKED_DEPENDENCY_AUDIT_ONLY.
- A2F-B01: P2_DESIGN_INPUTS_ONLY.
- A2F-B02: HOLD_STATIC_CLOSURE_UNPROVEN. Static inspection covered actual unit arguments, startup wrapper, Python 3.14.9 and candidate package dependency generation, but did not close all recovery branches, clean configuration, selected dependency generation or complete read/write closure. Offline feasibility remains UNKNOWN; do not infer infeasibility from missing evidence.
- A2F-B03: FORWARDING_NOT_FULLY_VERIFIED. A vendor journald drop-in enables syslog forwarding and rsyslog was active. Four historical stdout metadata records matched the inspected InvocationID; two native transport windows returned no rows. Native witness correlation and host/external forwarding boundary remain unproven.
- A2F-B04: HOLD_LIFECYCLE_AND_SOCKET_PREFLIGHT_UNPROVEN. ExecStop creates a planned-stop marker; ExecStopPost can kill processes in the service cgroup; ExecReload drains and restarts. The loaded socket snapshot showed no Hermes activation relationship, but dependencies can activate other jobs. Effective unit sources and dynamic side effects remain blocking.
- These are static findings, not empirical lifecycle safety or native startup proof. Actual containment OPEN; actual RC3 native proof NOT_RUN. No launcher implementation, namespace, service operation, P2, A2-I APPLY or A2-R is authorized by this audit.
- RC3 checker SHA-256 remains 8872088f13b012813d98b0cb354e84853a009bf7bb177718893224cd43cf52b2. Require genuine native witness and independent trusted InvocationID correlation; synthetic proof and installed-package identity are not loaded runtime proof.
- P1-R peer review requires one bounded static pass only (no P1-R2), closure of rsyslog outbound-forwarding audit and current gateway cgroup.procs stop-hook preflight, static trace of gateway/run.py and run_startup.py to determine whether zero-platform/zero-provider config aborts before quant-s5 register(ctx), and strict Python 3.12/3.14 ABI separation (only 55+11 pure-Python QUANT entries via quant_lib; no 3.12 C extensions or 51 research entries).
- P2-G+GV peer review recommends one synthetic-only source/build/negative-test task; zero Hermes, zero <HOST_CONFIG_PATH> and zero host journald. Use a dedicated single-file read-only release-dir mount separate from host-only preexec.json; test libsystemd memfd_create compatibility for the <=8 KB witness and deny memfd_create in final seccomp if unnecessary. P2-H remains blocked until P1-R is accepted as OFFLINE_STARTUP_FEASIBLE with safe rsyslog and P2-GV negative tests are independently accepted.
- A2-I APPLY and A2-R remain separate grants/windows (each <=900 seconds), with measured reversal headroom and socket-activation preflight; no implied service action or startup.

## Current Dependencies / Active Wave H gates
```mermaid
flowchart TD
  G1C[G1-C offline accepted] --> G3[G3 RC3 offline accepted]
  G3 --> PREP[A2-I PREP Run14 accepted]
  PREP --> A2F[A2-F plan blocked]
  A2F --> QA[Neon independent QA]
  QA -->|Separate Owner scope if justified| FIX[Offline prerequisite closure]
  FIX -->|Independent QA and separate apply authorization| APPLY[A2-I apply with gateway stopped]
  APPLY --> STOP[Gateway remains stopped]
  STOP -->|Separate A2-R authorization| FENCE[Effective startup containment]
  FENCE --> PROOF[Native runtime proof]
  PROOF --> GB[Gate B Field separately authorized]
  GB --> GC[Gate C Recurrence separately authorized]
  Q[QRKP exact digest approved] --> FPREP[B01 prep + B02-R1 protocol materialized offline]
  FPREP -->|External approval and separate count authorization still required| COUNT[Actual DEV count locked]
```
Actual startup containment gap persists after the A01 blocked audit. Apply is not authorized by preparation or offline acceptance; A2-I must not start the gateway. A2-R must establish effective service-scoped startup containment before start and independently verify MainPID/loaded runtime, using fresh transaction-specific grants and rollback coverage. Gate B/C remain separately gated; C01-R1 is specification-only and its 22 scenarios were not executed. No actual activation, operational readiness, external call, private account, DEV count, Holdout access or trade is authorized by this checkpoint.

Feishu bot/cards/interactions sole present client, no current PWA/native app investment. PUBLIC_MARKET bounded permission only; PRIVATE_USER_DATA future dedicated read-only layer not enabled; TRADE disabled. Proactive AI disabled pending principal binding, memory isolation and physical upstream budget enforcement. B2 remains frozen; no strategy promotion or proven profitability.

[R4.1/R4.2](V100_QUOTA_AWARE_MODEL_ROUTING_20261129.md) fully dual-WEB aligned: PEER-ACK-NEON-ROUTING-R42-20261129 / NEON_PEER_ACKNOWLEDGED_WITH_BOUNDED_GUARDRAILS. DOC-01 and DOC-02 accepted and closed separately. [R5](V100_RESOURCE_CONTINUITY_POLICY_20261129.md) unchanged; its older R4.2 pending reference is historical, superseded by the separate peer acknowledgement. [WEB Worker bootstrap](../docs-prompts/v1.0/V100_GPT62_WEB_ENGINEERING_WORKER_20261129.md). No permission expansion or auto-dispatch.

## Historical DOC-01 Wave G checkpoint — earlier 2026-11-29 (superseded)
All statuses, proposed gates, pending acknowledgements and execution observations in this snapshot are historical; the active Wave H checkpoint above controls.
The following dispositions are Owner/Controller-provided, reconciled with immutable Worker receipts; DOC-01 does not perform product QA or accept a candidate. No fresh T3 read or runtime inspection.

| Lane | Exact source and evidence | Scoped disposition |
|---|---|---|
| CLIENT-01 Run2 | 5ea6b318a42bc9fcfe6ed2a77b615eebc32b63b7; 157/157 targeted | Controller accepted offline UX only; no actual Feishu rendering/delivery or Field proof. |
| S9-P2 Run6 | 1ad3d9a189863037a8036c7d2a35ac9999ac8594; 29/29, 12/12 seal | Controller accepted offline closeout; E2-F02 closed within scope; serialized legitimate writer and integration visibility gate required, no cross-database atomicity. |
| Bridge Prep | 6f2d2ed89aa2d88075b6afbbfad5f0a2d5cf73dc; 90/90, 14/14 seal | Controller accepted isolated seam; synthetic verifier is not real S9 wiring or send authority. |
| G1 | Import 737be725a1da15e5055701e8e2a71878ef3b26ce; final fc8fb53a06f23cbb756c84f169d78f44166f8e84; 325/325, 18/18 seal | Integrated primitives partially accepted; G1-F01 remains. Normal Radar calls legacy scan and _deliver_alerts without S9 binding; Hermes product query lacks gate. No live bypass asserted; S9 default-off. Core CLI narrow lock-wrapper SHA-256 37b96220fe630791a9e31a65012659bff636320dcaa83a445044d6bfe253b1f4. Preserve frozen B2 and original Outbox identity. |
| G2 Run13 | QA-RECEIPT-NEON-G2-RUN13-AND-G1C-PLAN-20261129; 7/7 seal SHA-256 830f9a166f8eb004825d45f56f48bc187528d509650b367066abafb16dc38079 | CONTROLLER_ACCEPTED_OFFLINE_COMPATIBILITY_AND_G3_SPEC; exact 16-path proposal retained in sealed local G2 evidence. No build or activation. |
| G1-C Run1 | TASK-WAVEG-G1C-ENTRYPOINT-CLOSEOUT-20261129; feat/waveg-g1c-entrypoint-20261129; base fc8fb53a06f23cbb756c84f169d78f44166f8e84 | Owner authorized and dispatched Codex gpt-6.2-sol High, exact five-file scope, independent Neon WEB QA. RUNNING at historical Controller readback; start 2026-11-29T09:53:59.743Z; current status not refreshed. No duplicate dispatch. |

QRKP: Owner approved exact protocol digest d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76 (OWNER_APPROVED_EXACT_PROTOCOL_DIGEST_ONLY; OWNER_EXACT_DIGEST_APPROVAL_EVENT.json, recorded 2026-11-29T07:31:57Z). Formal executable protocol not materialized; external execution approval not issued; real DEV count not authorized. Preserve historical NOT_APPROVED source wrapper; F2-B separately locked, no outcomes or holdout, M_global=19.

## Historical DOC-01 dependency gates (superseded)
```mermaid
flowchart TD
  C[CLIENT-01 offline UX] --> B[Bridge Prep isolated seam]
  S[S9-P2 offline closeout] --> G1[G1 partial acceptance]
  B --> G1
  G1 --> G1C[G1-C exact entrypoint closure]
  G2[G2 offline compatibility and G3 spec] --> G3[G3 proposed RC3 release]
  G1C -->|Neon independent acceptance and separate Owner grant| G3
  G3 --> A2I[A2-I installation]
  A2I --> A2R[A2-R contained runtime proof]
  A2R --> GB[Gate B Field]
  GB --> GC[Gate C Recurrence]
  Q[QRKP exact digest approved only] --> F2B[F2-B locked: separate count approval]
```
G3: exact 16-path proposal only; full release regression under critical R5 profile (1200 MiB/1000 MiB). Manifest-bound RC2/RC3 apply and rollback, version-accurate proof, same pinned upgrader outside exchanged directories. Observed old plugin lacks native startup witness: rollback byte identity is not loaded runtime proof. No RC2 grant/transaction reuse for RC3. Run12 actual startup containment gap persists; A2 deferred. A2-I no gateway start; A2-R requires effective service-scoped containment and genuine independently issued grants/rollback coverage. Gate B and Gate C separately authorized. No runtime activation, real API calls, external approval issuance, DEV count or trade from this checkpoint.

Current client: Feishu bot/cards/interactions only, no current PWA/native app investment. PRIVATE_USER_DATA future dedicated read-only layer not enabled; TRADE disabled. Proactive AI blocked on principal binding, memory isolation, physical upstream budget enforcement. Frozen B2 remains sole eligible strategy; original Outbox identity preserved.

Historical DOC-01 routing snapshot: [R4.1/R4.2](V100_QUOTA_AWARE_MODEL_ROUTING_20261129.md), [R5](V100_RESOURCE_CONTINUITY_POLICY_20261129.md), [WEB Worker bootstrap](../docs-prompts/v1.0/V100_GPT62_WEB_ENGINEERING_WORKER_20261129.md). R4.2 Owner-authorized, Neon acknowledgement pending; R5 jointly accepted. No auto-dispatch. Exact local evidence paths and private T3 identifiers are in private DOC-01 receipt, not public docs.

## Historical Wave E/F accepted baselines and holds
| Lane | Exact source | Scoped disposition |
|---|---|---|
| E1 | 0d539f6cd29681c703a7196209cda770250b84ee | Run7 four RC2 wheels, 739/739, 36/36 seal; Neon accepted offline with bounded operational blocker. New manifest aaedda540c357a1ec268adb2108e4e06b1cd7163b13cb9189fab19eaa2510773; all four match prior Run5 wheel pins per Neon. |
| E2 | 0623f0dd529783dfab1e2537ae4ce7636eaf2d59 | 643/643, Sol offline acceptance with publication gate. |
| E3 | 5f3974b9e56c12c713bba03e5043d26342db8d59 | 165/165, Sol offline candidate acceptance; canonical digest aa76bd4a4110cc2da70c707065355fe5f0957ed52dfdea36068efc6ec9c3d229. |
| F1-R | 0d539f6cd29681c703a7196209cda770250b84ee | Run11 Neon accepted observed rollback baseline and offline rehearsal; 2320/2320 restore, 47/47 seal, observed not historical release. |
| F2-A | 5f3974b9e56c12c713bba03e5043d26342db8d59 | Sol accepted preparation only; 9/9 synthetic, prospective digest 34b3a75937939f0a7fb43320b43e2eebd2bc4555021a4c9ddaa7b25d6778af0b NOT_APPROVED (illustrative signoff timestamp; recompute on actual metadata). |
| F2-G | 1090dbae0dcf7b935bf8e92524f29e15c0a1f4ba | Sol accepted offline controlled CLI/loader/one-run ledger; 21/21 targeted, 168/168 inherited, 11/11 seal. Same-UID permissions are not independent authorization; pin externally issued exact artifacts. |
| F4 | 0dfbb246e43e83f304d4408f862bb82518833a1f | Sol bounded offline P2 accepted; 27/27 targeted, 645/645 inherited, 16/16 seal. E2-F01 closed; E2-F02 remains integration gate: reject misattribution of older unique B2 card sharing publication in later cycle. No live wiring. |
| A2 Run12 | 0d539f6cd29681c703a7196209cda770250b84ee | Phase A staging complete; A2_RUNTIME_FENCE_HOLD. 2320 baseline entries matched, 4 wheels staged, 12/12 verifier fixtures, 63/63 seal directly checked. Exact gateway startup/proc/native journald compatibility UNVERIFIED, genuine apply/rollback grants absent. Zero live changes/service actions; no runtime proof. Neon independent QA accepted safe stop and Phase A staging (QA-RECEIPT-NEON-A2-RUN12-AND-SPLIT-PLAN-20261129); Sol accountable concurrence. |

Historical observation only; critical resource profile below is not a blanket routine threshold. Test counts are evidence-specific and overlapping, not fresh independent reruns or a sum. Run12 seal 18b587f26b531521bb083b07e230c0d029502799010ee3c7dbe0f4f69983ead1. Operator last observed PID449 active, zero restarts, timers not-found/inactive, old environment remains. Post-reboot shared lock inode712231 last verified, root 0600, nlink1; fresh verify required. 1200 MiB pre-heavy floor / 1000 MiB sampled RSS target unchanged. Do not reuse Run5 override.

## Historical Package 1 execution update (earlier 2026-11-29; superseded by active Wave G checkpoint)
CLIENT-01 Run1 implementation commit aad31c1b55945924af41f774479e2cfbad5f6f95, 12/12 seal, RESOURCE_HOLD before pytest; Run2 dispatched and RUNNING under [R5 continuity profile](V100_RESOURCE_CONTINUITY_POLICY_20261129.md), original Orchestrator Neon thread. S9-P2 Closeout Run5 dispatched original Neon High thread from 0dfbb246; exact three-file write set, no production wiring, original resource contract remains. Neon exact-digest and metadata-delta QA accepted prospective digest d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76 NOT_APPROVED; Owner final lock and separate F2-B count authorization pending. A2 deferred. Do not duplicate dispatch. Prior checkpoint resource defaults apply to heavy/critical work; R5 governs prospective routine work.

## Historical next-gate proposals (earlier 2026-11-29; not current dispatch instructions)
1. Package 1 (dual-WEB aligned, Owner authorization pending): CLIENT-01 Feishu-only synthetic UX, AGY Orchestrator Neon (no effort flag), new disjoint worktree off 0d539f6c, Sol independent QA. No strategy/polling/AI budget expansion, no PWA/native client investment. Parallel WEB High final protocol lock preparation: H01/H02 only, AMB01–06 fixed; confirm actual canonical metadata/time and exact digest, then independent approval binding and separate Owner authorization of one real DEV blind count (AGY-B Neon High, Sol QA). No outcome or automatic rerun. Underpowered -> inconclusive.
2. Package 2 (dual-WEB aligned, Owner maintenance authorization pending): A2-I installation and disk identity activation, then A2-R contained runtime identity proof, original Codex Sol High, Neon WEB High QA. Reuse Run12 staged candidate and Run11 rollback baseline; revalidate exact pins, 2320 entries, device/inodes and independent grants. Stop only named gateway for A2-I; never start it in A2-I. Native apply and rollback grants each <=900s, with actual verified reversal coverage before mutation. Before A2-R start, establish effective independently reviewed temporary containment (egress/IPC, proxy neutralization, proc/native journald proof); verify actual MainPID/loaded code after start. Schedule immediately in bounded approved window or obtain explicit Owner acceptance of continued inactive state with valid rollback arrangements. On failure, stop and restore exact prior venv and managed assets with genuine rollback grant; no uncontained restart. Ordinary connected human-only service restoration separately authorized at Gate B/post-A2-R. No repeat blanket rehearsal.
3. F2-B real count remains separately locked; final lock approval is not count authority.
4. Unified product integration: close F4 legacy recovery residual, wire publication guard, pin combined source/release and run integrated regression, without implicit research merge or strategy promotion.
5. Gate B Field and Gate C Recurrence separate Owner approvals and proof; three native proactive blockers persist: principal binding, memory isolation, physical upstream budget. PUBLIC_MARKET bounded, PRIVATE_USER_DATA locked, TRADE disabled; no real new calls or scheduler activation. Frozen B2 sole eligible, M_global=19, no strategy promoted or proven profitable.

## Historical routing and governance (earlier R4; current R4.1/R4.2 and R5 above control)
[Owner R4 quota-aware joint decision addendum](V100_QUOTA_AWARE_MODEL_ROUTING_20261129.md) is active for future routing and dual-WEB aligned per QA-RECEIPT-NEON-A2-RUN12-AND-SPLIT-PLAN-20261129. High default for sustained engineering rather than blanket XHigh, Orchestrator Neon for suitable mixed-intensity work. Same test/QA/authorization bar, no automatic downgrade or reroute. Six remaining core Worker tasks are a planning estimate, excluding extra approval/conditional blocker runs. See [historical roadmap](V100_WAVED_ROADMAP_20261128.md) for prior context. Coequal WEB Controllers, one accountable per task, direct opposite-family independent QA, no routine local QA-only agents, exact Owner dispatch authorization.
