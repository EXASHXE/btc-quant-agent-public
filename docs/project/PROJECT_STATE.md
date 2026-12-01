# QUANT v1.0 — Project State

**As of:** 2026-12-01 UTC  
**Status:** M2/M3/F2-B closeouts complete · Wave 3 closed for Wave I progression by Owner waiver · Wave I Package I-1 running in isolated v1.1 development · 139 targeted tests PASS · full offline suite running with partial editable-mode failures · Gate C deferred · In-process RC3 runtime unverified

This is the single source of truth for current project status. It is not an execution grant.

## 1. Product baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot.

- Symbols: BTCUSDT, ETHUSDT, SOLUSDT.
- Intended timeframe stack: 1D background → 4H regime → 1H setup → 15m trigger → 5m/quote actionability.
- Client direction: Feishu bot, deterministic cards, and human-origin interactions. PWA/native app work is deferred.
- Frozen B2 is the preserved deterministic decision baseline. No profitability or Alpha claim is accepted.

## 2. Accepted release and deployment state

- RC3 release source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 release manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- All four RC3 distributions report version 1.0.0rc3.
- M2 A2-I TXN-LITE: accepted as ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN. Apply changed exactly five managed files; RC2 was preserved; rollback was NOT_ATTEMPTED. Execution evidence seal: a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408 (9/9).
- M3 Option A: separately Owner-authorized lean startup and Controller closeout accepted as ready for Gate B preparation; RELEASE_MANIFEST placement and B01 proof-tier alignment were deferred to Gate B preparation. At M3, the live 39-GET scan had not run and PREFLIGHT_RADAR remained READ_ONLY_OFFLINE_PREFLIGHT / STAGE4A_DRY, and in-process RC3 runtime remains RUNTIME_UNVERIFIED.
- A2-R-LITE Phase 2: accepted only as an isolated temporary-profile plugin load/registration smoke test. It does not prove production handlers, Feishu connectivity, provider calls, or recurring service behavior.

## 3. Research state

F2-B has one completed DEV-only single-use blind-count event. Its accepted interpretation is BLIND_INSUFFICIENT_POWER / INCONCLUSIVE, not evidence of strategy efficacy.

- M_global=19; DSR increment = 0.
- Zero forward outcome prices read and zero forward outcomes materialized were reported.
- No candidate was promoted.
- Holdout remains locked.
- No additional F2-B invocation, new outcome-based trial, or Holdout access is permitted by the current baseline.

## 4. Personal MVP planning baseline

The Owner accepted the personal MVP planning cut; Sol accepted bounded specification corrections LB-F01–LB-F05.

| Disposition | Scope |
|---|---|
| KEEP | quant_transport; quant_core with frozen B2 and Radar V2; quant_agent_bridge for Card A, query, feedback, manual journal and split-role passthroughs; native Hermes quant-s5 with QUANT_S5_RUNTIME_PROBE unarmed; manual s6-radar CLI |
| FREEZE off the MVP path | S9; Layer 2; Proactive AI/Card B; quant_research; background quant-s6-radar timers |
| RETIRE from the operational plan / RC4+ | P2-H custom harness; unbuilt A2-R ctypes correlator; quant-s5-analysis.* timer/stub |

Under LB-F01, do not edit RC3 code or physically remove manifest-verified files, including quant_research and run_analysis.py. The module catalog retains the complete RC3 inventory.

## 5. Current gates

| Gate | State | Boundary |
|---|---|---|
| M2 installation | CLOSED | Installed-stopped scope only |
| M3 Option A startup | CLOSED | Startup accepted; in-process runtime unverified |
| G-03 reliability | PARTIALLY RECONCILED / QA PENDING | M3 recorded three warnings; Wave 3 LB-01 records TimeoutStopUSec=4min, NRestarts=0 and NeedDaemonReload=no. Other warnings are not reverified here. |
| Lean Gate B | CLOSED_FOR_WAVE_I_PROGRESSION_BY_OWNER_WAIVER | Owner waiver OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z permits progression; LB-06/LB-07 are waived, not independently accepted or relabeled PASS. |
| Gate C | DEFERRED TO OPTIONAL PHASE 2 / UNAUTHORIZED / NOT RUN | Twelve recurrence/stability scenarios; separate Owner decision and grant |
| PRIVATE_USER_DATA | LOCKED | No live private API integration or account read |
| TRADE | DISABLED | No order route or automated execution |
| S9 | DEFAULT_OFF | No production strategy activation |
| Proactive AI / Card B | DISABLED | F01–F06 remain blockers; separate authorization required |
| HOLDOUT | LOCKED | No access |

M3 closeout resolved the authorization provenance of the earlier unexpected Gateway-start observation and closed G-01/G-02. G-03 requires reconciliation against Wave 3 evidence; G-04 remains binding. No systemd/unit/config remediation is authorized by this status record.

## 6. Wave 3 Lean Gate B closure and Owner waiver

The Wave 3 execution bundle remains historical evidence: specification 2/2, preparation 4/4, execution 9/9. The execution seal is e11923c9297bcf77d468d514b3f8d9a8e362206f4e18a80ed49d2cac1bf1138c. The Worker reported LB-01–LB-05 PASS, while LB-06 and LB-07 were unresolved in the execution handoff.

At 2026-12-01 08:48:24 UTC, the Owner issued OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z and authorized direct progression into Wave I Package I-1 offline development. This closes Wave 3 as a progression gate only. It does not convert LB-06/LB-07 into technical PASS, independent QA acceptance, recipient-display proof, or permission for another scan, Feishu send, journal write, service action, or Gate C execution.

## 7. Wave I — v1.1 staged development

Wave I develops the next-generation monitoring and event-driven intelligence path in an isolated v1.1 development repository initialized from the frozen RC3 release archive. It does not modify, rebuild, deploy, or replace the frozen RC3 release.

Sequence: I-1 → I-2 → I-3. Only I-1 is currently Owner-authorized and dispatched.

### I-1 — Monitoring, multi-symbol, Keep-Alive and durable Event Bus

- Task: WAVE-I-PKG-I1-MONITORING-MULTISYMBOL-EVENTBUS-20261201.
- Owner authority: OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z.
- Accountable Controller: Gemini 4 Neon WEB. Executor: T3 Codex, requested gpt-6.2-sol High. Provider-reported executed identity for the active run is UNKNOWN.
- Resource class: R5 Ordinary; offline development and synthetic/pytest validation only.
- Isolated development branch: feat/v1.1-realtime-intel.
- Frozen source baseline: RC3 commit c6d0ea8b79ba14b13a182a03164a2505e0239e27; source archive SHA-256 79ab4fcf412e656a07bfacedf155082d0ac73a9653336f6453356bd8c70197b8.
- Initial local baseline commit: 770a4f201f99f23d30874c040dda1b650751473f.

I-1 deliverables:
1. Config-driven USD-M symbol universe: default BTCUSDT/ETHUSDT/SOLUSDT, up to ten validated symbols, request/weight budgeting, per-symbol fault isolation, and global source/clock fail-closed behavior.
2. Bounded HTTPS Keep-Alive/connection reuse on the explicit local-proxy path, preserving the 5,000 ms CLOCK_UNCERTAIN guard, CA pinning, hostname verification, and retry=0.
3. Durable local SQLite candidate event bus with deterministic event IDs, deduplication, cooldown, bounded queue/TTL, restart/idempotency behavior, and strict 0600 database creation/open permissions.
4. Deterministic semantic event classification and frozen CandidateEventV1 / AccountContextV1 contracts. The account-context default remains UNAVAILABLE_LOCKED.
5. Safe/off scheduled-monitoring templates, non-overlap protection, and bounded rolling retention for Radar sidecar context.
6. Offline regression proving frozen B2 V1 behavior and REPLAY_MATCH parity, multi-symbol limits, transport security, Event Bus behavior, contract validation, retention, and dependency boundaries.

Current execution snapshot (last direct T3 inspection: 2026-12-01 09:10:30 UTC):
- Run ordinal 2 is RUNNING in the existing Codex thread; do not create a duplicate worker.
- The first broad offline test attempt reported 63 passed and 55 failed (118 total), with loopback-socket and Git-ancestor scratch restrictions. That failed attempt is preserved. After the Owner-approved test-only scratch adjustment, the affected suites passed 139/139, covering ten-symbol scans/replay, a reused local-proxy tunnel, and scheduled event publication with the Event Bus enabled and disabled. Full offline validation in editable and wheel-install modes is now running. The partial editable-mode log has surfaced failures; final totals and diagnosis are pending, and no full-suite result is accepted yet.
- At 2026-12-01 09:10:49 UTC, the Owner approved private system temporary storage for synthetic pytest scratch only; sealed reports remain in the authorized Wave I QA evidence directory. This is a bounded test-only scope extension and does not authorize any live network, service, account, research, or deployment action.
- No final I-1 handoff, independent QA receipt, Controller acceptance, or final evidence seal exists yet. Partial source edits are in progress and must not be described as a completed package.
- The I-1 task contract prohibits changes to the frozen RC3 release, the v1.0 runtime repository, live venvs, systemd/services, /etc configuration, research/Holdout data, live Binance/Feishu/LLM calls, GitHub push, and trade code.

### I-2 — Event-driven LLM evaluation

Planned follow-on only, not dispatched. Consume the frozen CandidateEventV1 contract, perform bounded event-driven LLM evaluation, and produce selective human-facing Feishu cards without changing deterministic Core market state. I-2 depends on I-1 implementation acceptance and a separate task authorization.

### I-3 — Read-only account context

Planned follow-on only, not dispatched or authorized. Integrate the AccountContextV1 boundary with Layer 2 only after a separate Owner authorization for read-only private account access. Until then the implementation must remain UNAVAILABLE_LOCKED; TRADE remains disabled.

## 8. Immediate controls

1. Let the existing I-1 full offline suite finish in both install modes; preserve the initial failed attempt and the 139-test targeted pass separately.
2. Require the I-1 Worker handoff, sealed offline tests, opposite-family QA, and Controller closeout before dispatching I-2.
3. Keep I-3 unstarted until I-2 is accepted and a separate Layer 2 read-only authorization exists.
4. Preserve the RC3 release, M2/M3 boundaries, PUBLIC_MARKET limits, PRIVATE_USER_DATA lock, TRADE disablement, S9 default-off, Proactive AI disablement, and Holdout lock.

**No auto-dispatch.** This file records the exact I-1 authorization and current progress; it does not authorize any follow-on package, production startup, service operation, live external call, private-account read, research rerun, Holdout access, strategy promotion, Gate B/C execution, or trade.

**No auto-dispatch.** This file does not authorize service operations, live market/model/Feishu calls, private-account access, research reruns, Holdout access, strategy promotion, Gate B/C execution, trades, commits, or GitHub publication.
