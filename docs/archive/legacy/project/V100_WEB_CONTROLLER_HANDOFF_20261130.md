> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current queue is superseded by docs/project/V100_WEB_CONTROLLER_HANDOFF_20261201.md. Do not use this snapshot to infer current execution state or authorization.

# QUANT v1.0 — WEB Controller handoff and current gate register

Date: 2026-11-30 UTC+8  
Mode: READ_ONLY_AUDIT_AND_PLANNING / NO_AUTO_DISPATCH  
Authority: Current task ownership and handoff register; not an execution grant.

Read the [Active Checkpoint](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261130.md), [Documentation Index](V100_DOCUMENTATION_INDEX_20261130.md), [R4 Routing](V100_QUOTA_AWARE_MODEL_ROUTING_20261130.md), [R5 Resource Policy](V100_RESOURCE_CONTINUITY_POLICY_20261130.md) and [WEB Role and Deliverable Contract](V100_WEB_ROLE_AND_DELIVERABLE_CONTRACT_20261130.md).

## 1. Current status and evidence authority

| Lane | Accountable / reviewer | Current state | Boundary |
|---|---|---|---|
| G1-C / G3 RC3 | Prior scoped Controllers; Neon independent QA | Offline accepted: 443/443 and 909/909 | RC3 NOT_DEPLOYED |
| A2-I PREP Run14 | Sol planning; Neon QA | Accepted: 2320/2320 baseline entries; 53/53 seal | Inactive stage; no Apply/Start grant |
| A01 / A2F2 | Sol accountable; Neon independent QA | Accepted only as a blocked dependency audit; 5/5 seal | No effective containment or native runtime proof |
| P2-H / custom launcher | Sol/Neon peer review | Design contract ACCEPTED_WITH_BOUNDED_CORRECTIONS; design delivery BLOCKED_WITH_EVIDENCE | Custom C/seccomp/pivot_root route sunset; preserve evidence, do not resume |
| P2H-A1/A2/A3 | Owner-interrupted | T3 threads confirmed interrupted | No new work or resumption |
| A04 P2-G+GV | Synthetic validation | T3 thread completed | Synthetic-only; no Hermes integration or production proof |
| A2-R-LITE | Sol/Neon cross-audit; Owner decision | Owner-requested design direction; not dispatched | One isolated pre-deployment smoke test; no real secrets or external network |
| DOC-01 / DOC-02 | Prior scoped Controllers | Accepted and closed | Historical scoped dispositions |
| DOC-03 / DOC-04 / DOC-05 | Neon independent QA | Accepted offline documentation syncs, 3/3 seals each | No product/runtime acceptance |
| DOC-06 / DOC-06-R1 | Sol accountable; Neon independent QA | Worker sync complete; DOC-06-R1 offline correction scope accepted (receipt `QA-RECEIPT-NEON-DOC06R1-20261130`; 5/5 seal) | No pending Neon QA in the recorded documentation scope |
| DOC-07 | Sol accountable; Neon independent QA | Neon QA `ACCEPTED_WITH_BOUNDED_CORRECTIONS`; F01/F02 corrected; Sol Controller closeout `CTRL-CLOSEOUT-SOL-DOC07-20261130` issued | Offline documentation scope closed; no Git mutation or operational grant |
| F2-B | Neon execution planning; Sol independent QA | Contract review ACCEPTED_WITH_BOUNDED_CORRECTIONS | Actual DEV count HARD STOP |
| C01-R1 | Sol technical disposition; separate Owner gates | Offline Gate B/C specification accepted | 22 scenarios unexecuted; no live Feishu or recurrence |

The P2H-A1/A2/A3 T3 threads were read back as interrupted. Their command histories show read-only inspection only; no repository writes were observed in those interrupted runs. Neon reported no orphan evidence directories from those threads. Do not infer a runtime pass from clean interruption.

## 2. Sol cross-audit of Neon mainline realignment

Disposition: CONCUR_WITH_BOUNDED_CLARIFICATIONS.

1. Sunset the custom C launcher, hand-written seccomp BPF, pivot_root bootstrap and exhaustive CPython 3.14.9/glibc closure for this one-time personal plugin smoke test.
2. Preserve A01/A03/A04/A04-R1/P2-H evidence as immutable historical evidence. P2-H's design contract review and blocked design delivery are different dispositions and must remain separately labelled.
3. Replace the old test-harness route with A2-R-LITE: fresh non-secret HERMES_HOME, env -i allowlist, non-root identity, explicit filesystem boundary and standard network namespace with only necessary loopback.
4. Use standard systemd/unshare/setpriv capabilities only after verifying actual WSL support. No custom C, custom seccomp or pivot_root. Capture stdout/stderr directly; native sd_journal_send is not a blocker for this smoke test.
5. A2-R-LITE is not a production service-start grant, deployment acceptance or a hostile-code sandbox. A2-I APPLY, any production start/runtime proof and Gate B/C retain their applicable separate authorizations.
6. F2-B is priority work only after its bounded contract corrections and execution prerequisites. Its peer review is not the real DEV count grant.
7. The earlier DOC-07 deferral is superseded by the Owner's current explicit request for the complete V100 documentation consolidation. This handoff does not authorize GitHub push.

## 3. A2-R-LITE minimum contract

- Fresh temporary HERMES_HOME and HOME; minimal test config only.
- Dedicated non-root identity; no inherited root privileges.
- env -i with a short explicit allowlist; no provider, Feishu, proxy or account secrets.
- Exact RC3 quant-s5 payload staged read-only and checked against frozen release pins.
- No access to real <PRIVATE_LOCAL_PATH>, credential stores, production configuration, quant research databases, DEV, Holdout, production ledger or host IPC sockets such as DBus, Docker, journal and proxy sockets. Only test-private sockets may be exposed if demonstrably required.
- Isolated network namespace. If Gateway startup requires loopback, bring lo UP with standard setup tools before dropping setup capabilities; verify lo is the sole interface with 127.0.0.1/8 and zero non-loopback/default/external routes or DNS path. The Hermes process itself receives no CAP_NET_ADMIN.
- Prefer verified systemd transient isolation (PrivateNetwork, PrivateTmp, ProtectHome, ProtectSystem=strict, explicit InaccessiblePaths, narrow ReadWritePaths, NoNewPrivileges and empty CapabilityBoundingSet). If using unshare, establish both network and mount namespaces plus explicit hidden/bind paths and privilege drop. If the filesystem boundary is not demonstrable, HOLD.
- Close inherited descriptors except required standard streams.
- One invocation, bounded timeout, no restart/reconnect/retry/background continuation.
- Capture stdout/stderr and bounded private logs; verify actual plugin load/register, exit code, process identity, filesystem boundary, network boundary and cleanup.
- If minimal configuration cannot reach plugin registration, return BLOCKED_WITH_EVIDENCE. Never add real credentials or relax isolation to force PASS.

F2-B contract/prerequisite preparation and A2-R-LITE static design/preflight may proceed in parallel when write sets are disjoint (both R5 Light). A2-R-LITE design/preflight is R5 Light. The actual one-shot Gateway run is R5 Ordinary, uses the existing shared heavy lock and must not overlap the F2-B count.

## 4. F2-B current contract and hard stop

- Frozen F2-G source commit: 1090dbae0dcf7b935bf8e92524f29e15c0a1f4ba.
- B02-R1 protocol materialization accepted offline only; raw SHA-256 9685ea907aa1d174d01be4391510546df069fbc50616b30826e0ac7ab50e673a; canonical digest d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76.
- Batch 4 peer contract review: ACCEPTED_WITH_BOUNDED_CORRECTIONS.
- Use --output-json only; omit --output-markdown.
- Before lock acquisition, verify the actual quant-research executable and interpreter/import origin resolve to the frozen F2-G source at the exact commit.
- The final task prompt must explicitly resolve the resource profile ambiguity identified by B4CR-F2B-01, including MemAvailable, SwapFree and RSS criteria.
- B03-ISSUE external approval artifact is issued; Neon accepted its issuance/binding only as `CONTROLLER_ACCEPTED_B03_ISSUANCE_BINDING_ONLY` (receipt `QA-RECEIPT-NEON-B03-ISSUE-20261130`; manifest seal `816c69da935b8b408a38ea2db36deef53132ea484598a16efe2cdd52d46ab4cf`). This is not an F2-B run grant; Owner single-count execution authorization remains NOT_GRANTED.
- Executor after all prerequisites and separate authorization: AGY-B Neon High. Sol WEB is the independent QA reviewer.
- One invocation only; no retry; no Holdout; preserve FAILED_LOCKED claim state. No strategy promotion.

Current flags: F2B_REAL_DEV_COUNT_NOT_AUTHORIZED; F2B_EXECUTION_NOT_RUN; M_global=19; DSR increment=0; HOLDOUT_LOCKED.

## 5. Ownership and next decisions

| Work | Accountable Controller | Reviewer | Next action |
|---|---|---|---|
| DOC-06 / DOC-06-R1 | Sol | Neon | Offline documentation correction scope accepted; no pending Neon QA in the recorded scope |
| DOC-07 | Sol | Neon | Controller closeout issued; offline documentation scope closed; Git commit/push remains separately authorized |
| F2-B | Neon | Sol | Correct execution contract and verify prerequisites; wait for separate Owner authorization |
| A2-R-LITE design | Sol or Neon, named per task | Opposite WEB family | Complete exact design contract; no dispatch from this handoff |
| A2-R-LITE actual run | Named in final Owner-authorized task | Opposite WEB family | One R5 Ordinary invocation under existing lock |
| A2-I APPLY | Named in separate apply contract | Opposite WEB family | Fresh drift check and distinct Apply/Rollback grants |
| Production start/runtime proof | Named in separate exact task | Opposite WEB family | No start until the actual scope and standard service boundary are explicit |
| Gate B / Gate C | Named separately | Opposite WEB family | Separate Owner authorization for each gate |

## 6. Dependency map

~~~mermaid
flowchart TD
  RC3[RC3 offline accepted] --> PREP[A2-I PREP accepted]
  PREP --> LITE[A2-R-LITE isolated smoke test]
  LITE --> APPLY[A2-I APPLY: separate Owner grant]
  APPLY --> START[Separate production start/runtime proof]
  START --> GB[Gate B: separate grant]
  GB --> GC[Gate C: separate grant]
  F2PREP[F2-B contract/prerequisite closure] --> F2AUTH[Owner single-count authorization]
  F2AUTH --> F2RUN[One F2-B run under shared lock]
  DOC06[DOC-06-R1 offline correction QA accepted] --> DOC6C[Recorded documentation scope closed]
  DOC07[DOC-07 Neon QA and Sol Controller closeout accepted] --> DOC7C[No further offline documentation action]
~~~

## 7. Global boundaries

No auto-dispatch. No actual DEV count, Holdout access, private account, trade, live market/model/Feishu call, production service action, deployment, recurrence, S9 activation, proactive AI enablement, merge, commit or push without the exact applicable Owner authorization. Documentation and peer review do not change these gates.

[This handoff is the current queue authority. The Active Checkpoint is the current project-status authority.]
