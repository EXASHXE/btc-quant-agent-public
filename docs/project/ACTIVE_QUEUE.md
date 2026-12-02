# QUANT v1.0 — Active Queue

**As of:** 2026-12-02 03:15:00 UTC / 2026-12-02 11:15:00 UTC+08:00
**Queue status:** G0 consolidated candidate (`69bd108`) ACCEPTED_OFFLINE · G1 live 8-route read-only probes PASS · G4 read-only scientific design RUNNING · G2/G3/G5 planned

This is the only live task queue. Project status remains in [PROJECT_STATE.md](PROJECT_STATE.md).

## 1. Active work / next valid gates

| Priority | Task | Accountable Controller | Independent reviewer | State | Next valid action |
|---|---|---|---|---|---|
| Active | G4 — `PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202` | Neon WEB | Neon WEB (cross-family for Codex) | OWNER_AUTHORIZED / RUNNING | Codex produces read-only Certified Point-in-Time OI spec and Shadow-vs-B2 preregistration protocol; zero repo/Holdout writes |
| P0 | G2 — Native Daily-Use Runtime & Minimal Release | To be assigned | Opposite family | PLANNED / NEXT_ENGINEERING_GATE | Wire native Hermes V2 adapter, actual Feishu callback/text ingress, independent Guardian cadence, and default-off rollout/rollback on `69bd108` |
| P1 | G1 closeout — Static CA Pin & Nonzero Live Protection | Owner decision first | Opposite family | PARTIAL_PROBES_PASS | All 8 Layer 2 GET routes live-verified (`PASS`); pin static CA bundle outside OS auto-updates; natural nonzero position protection verified when naturally held (no test trades) |
| P1 | G3 — 7-Day Bounded Operational Qualification | Owner decision first | Opposite family | PLANNED / DEPENDS_ON_G2 | Bounded 7-day 3-symbol observation window measuring latency, freshness, weights, breaker recovery, LLM usage, and real human callbacks |
| P1 | Sol WEB F04–F06 residual branch recheck & II-A provenance | Neon WEB | Sol WEB | OPEN_BOOKKEEPING | Optional Sol recheck of remaining F04–F06 branches on `69bd108`; II-A dedicated closure remains unverified |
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
| **G1 Live 5-Route & History Probes** | **COMPLETED (read-only on `69bd108`)** | **Live bounded probes PASS** | **All 8 Layer 2 GET routes verified (`openOrders`/`openAlgoOrders` OK; `userTrades`/`income`/`allOrders` SYNC_COMPLETE); temp approvals removed** |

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

G0 offline consolidation (`69bd108`) is accepted offline; G1 bounded live probes for all 8 Layer 2 GET routes passed with temporary approvals removed and production approvals untouched; G4 read-only scientific design is running under Owner authorization. Live public recurrence, G2 runtime rollout, production deployment, strategy activation, and Holdout access require their applicable explicit grants. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, and `S9=DEFAULT_OFF`. No auto-dispatch.
