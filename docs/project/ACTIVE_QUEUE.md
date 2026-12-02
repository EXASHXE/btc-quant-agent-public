# QUANT v1.0 — Active Queue

**As of:** 2026-12-02 08:20 UTC / 2026-12-02 16:20 UTC+08:00
**Queue status:** G0/G2/G4-OI/G2.5-UX ACCEPTED_OFFLINE at a26b1b7 and host installed-stopped (0 active timers); next gate is Owner Stage 2 host bootstrap & 1-shot 5-symbol read-only preflight -> G3 7-day observation.

This is the only live task queue. Project status remains in [PROJECT_STATE.md](PROJECT_STATE.md).

## 1. Active work / next valid gates

| Priority | Task | Accountable Controller | Independent reviewer | State | Next valid action |
|---|---|---|---|---|---|
| P0 | Path B — `PKG-G3-STATIC-CA-5SYM-PREFLIGHT-PLAN-20261202` | Neon WEB | Sol WEB (opposite family for AGY-B) | OWNER_AUTHORIZED / RUNNING | AGY-B is preparing the offline static CA and preflight runbook and G3 plan |
| P0 | G1 closeout — Static CA Pin & Nonzero Live Protection | Owner decision first | Opposite family | STEP_2_RECONCILED / CLOSEOUT_OPEN | Static CA pinning and natural nonzero-position protection remain open. Live verification requires separate grants and natural positions. |
| P1 | G3 — 7-Day Bounded Operational Qualification | Owner decision first | Opposite family | PLANNED / LIVE_AUTHORIZATION_PENDING | Qualify cadence, freshness, weights, breaker recovery, LLM usage, and real human callbacks after review of the offline plan |
| P1 | Sol WEB F04–F06 residual branch recheck & II-A provenance | Neon WEB | Sol WEB | OPEN_REVIEW | Reconcile remaining F04–F06 branches against 69bd108 without claiming cross-family QA of Codex implementation; II-A dedicated receipt remains unverified |
| P2 | G5 — Wave III/IV (Macro/Sentiment, WS Sentinel, 2nd Market) | Owner decision first | To be assigned | DEFERRED_BY_OWNER | Revisit only after stable daily use (G3); no speculative abstraction |
| P2 | Remaining G-03 warnings and Gate C | Owner decision first | Opposite family | SEPARATE_GATES | No implied activation |

Canonical delivery and acceptance criteria: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md).

### Completed development deliveries

| Package | Worker status / revision | Python 3.12 tests per install mode | Scope |
|---|---|---|---|
| I-1..I-3 & Wave I consolidation | COMPLETED, ff20718 | 1019 | Owner closed progression |
| II-A | COMPLETED, a780bbe | 1039 | Worker-reported; independent closure not verified |
| L2 fix | COMPLETED, a795203 | 74 focused | Neon ACCEPTED_WITH_BOUNDED_SCOPE; Owner RO FRESH USER_SUPPLIED |
| II-B1 | COMPLETED, 4ac46a5 | 1052 | Sol HOLD_CORRECTIONS_REQUIRED (`F01–F06`) retained as historical receipt |
| II-B2 | COMPLETED, 272ee55 | 1061 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-B2-20261201`) |
| II-C strategy core | COMPLETED, dccb047 | 1072 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-C-20261202`); macro/sentiment & WS deferred |
| II-FIX B1 integration | COMPLETED, 766489c | 1091 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-FIX-20261202`); Sol confirmed F01/F02/F03 offline path |
| P1-B Live E2E Acceptance | COMPLETED (read-only on `766489c`) | 4 live/drill stages PASS | Component-level live market, RO account, native Hermes LLM, and Feishu acks; not sustained daily-use proof |
| 11-Capability Architecture Audit | COMPLETED (pinned `766489c`) | Read-only audit | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-ARCH-AUDIT-20261202`); 35 findings & P0–P2 roadmap |
| Multi-Regime Strategy Suite | COMPLETED, 4d48c8b | 1110 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-STRATEGY-REGIME-SUITE-20261202`); 3 `SHADOW_ONLY` families |
| P0 Daily-Use Hardening | COMPLETED, 66386ff | 1122 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-P0-HARDENING-20261202`) |
| P1 Architectural Simplification | COMPLETED, de0648f | 1115 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-P1-ARCH-20261202`) |
| **G0 Consolidated Candidate** | **COMPLETED, 69bd108** | **1127** | **Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-V12-CONSOLIDATED-20261202`, 25/25 targeted reproduced); frozen paths 0 diff** |
| G1 Live 5-Route & History Probes | COMPLETED probes on 69bd108 | Bounded route success | Step 1 R2 PASS. Step 2 RECONCILED_PROBE_SCRIPT_ENUM_MISMATCH, original aggregate PARTIAL_OR_FAIL receipt retained. Temporary approvals removed per receipts. Overall qualification open. |
| G4 Scientific Design | WORKER_DELIVERED on 69bd108 | Report-only, 3/3 seal | Neon ACCEPTED_DESIGN_ONLY with four non-blocking pre-enrollment notes. Owner preregistration decision pending. |
| G2 Native Daily-Use Runtime & 5-Symbol Expansion | FAST_FORWARDED to d90b7810 | 1137/1137 per mode, Worker-reported | Neon ACCEPTED_OFFLINE and reproduced 85/85 targeted offline. Frozen paths 0 diff. |

No further Worker dispatch is inferred. Exact provenance and limitations: [PROJECT_STATE](PROJECT_STATE.md).

## 2. Closed lanes — no follow-on implied

| Lane | Disposition | Limit |
|---|---|---|
| Wave I progression | OWNER_DECLARED_CLOSED | Offline consolidation complete; not release/deployment acceptance |
| Wave 3 Lean Gate B progression | CLOSED_BY_OWNER_WAIVER | LB-06/LB-07 waived for progression; not independently accepted as PASS |
| M2 A2-I TXN-LITE | Controller-closed | RC3 installed-stopped only |
| M3 Option A | Controller-closed | Startup accepted; in-process runtime unverified |
| F2-B single-use blind audit | Controller-closed | DEV-only evidence; inconclusive; no rerun |
| A2-R-LITE Phase 2 | Accepted | Isolated plugin registration only |
| G1-C / G3 / RC3 | Offline release accepted | Not production runtime proof |
| DOC-06 / DOC-07, Wave H, and P1-A docs lanes | Closed within their documentation scopes | No runtime or operational acceptance |

## 3. Global queue rules

- One accountable Controller per task; name the opposite WEB family as independent reviewer when QA is required.
- No duplicate dispatch, autonomous child-task dispatch, or automatic retry.
- A task proposal or prompt is not a dispatch. T3 launch/send/steer requires exact Owner confirmation for the task, executor, scope, and start mode.
- Use one writer per path. Parallel tasks require disjoint worktrees and write sets.
- Preserve all dirty, staged, untracked, and immutable evidence. Never reset, clean, stash, or overwrite unrelated work.
- Record Worker delivery, independent QA, Controller acceptance, and Owner authorization as separate states.
- A completed queue item does not authorize a follow-on task.

## 4. Current execution authority

G0 and G2 are accepted offline. G1 receipts establish bounded route observations, with Step 2 reconciled and temporary grants removed per receipt. G4 is accepted as design only. Path B is authorized for offline planning. Live public recurrence, provider, Feishu, Layer 2, deployment, service operations, and G3 qualification require separate applicable grants. TRADE=DISABLED, HOLDOUT=LOCKED, S9=DEFAULT_OFF. F2-B remains closed and no strategy promotion is authorized.
