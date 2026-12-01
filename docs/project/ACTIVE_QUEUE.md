# QUANT v1.0 — Active Queue

**As of:** 2026-12-01 17:22:01 UTC / 2026-12-02 01:22:01 UTC+08:00 (Owner authorization reference)
**Queue status:** P1-A docs and P1-B live E2E authorized in parallel · reviewed integration accepted offline · original B1 HOLD retained · Sol confirmation pending

This is the only live task queue. Project status remains in [PROJECT_STATE.md](PROJECT_STATE.md).

## 1. Active work / next valid gates

| Priority | Task | Accountable Controller | Independent reviewer | State | Next valid action |
|---|---|---|---|---|---|
| P1-A | PKG-P1-DOCS-SYNC-20261202 | Neon WEB | Neon WEB | OWNER_AUTHORIZED / INDEPENDENT_QA_PENDING | Codex validates and commits the canonical docs locally, then hands off for Neon review |
| P1-B | PKG-P1-LIVE-E2E-ACCEPTANCE-20261202 | Per P1-B task | Per P1-B task | OWNER_AUTHORIZED / LIVE_E2E_RESULT_PENDING | AGY verifies live read-only account access, a real native Hermes LLM provider and interactive Feishu E2E under applicable grants. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`. |
| — | II-FIX confirmation against original B1 findings | Neon WEB | Sol WEB | PENDING_SOL_CONFIRMATION | Confirm F01–F06 against 766489c. Neon WEB offline acceptance and the original B1 HOLD are both recorded. |
| P1 | Certified OI history for shadow feed | Owner decision first | To be assigned | OPEN_LIMITATION | Decide need; Squeeze+OI abstains on current uncertified feed |
| P1 | Minimal macro/sentiment and intelligence reports | Owner decision first | To be assigned | DEFERRED_BY_OWNER | Separate design/approval; not part of completed II-C core |
| P2 | Historical Algo orders / WS Sentinel | Owner decision first | To be assigned | DEFERRED | Revisit history as needed and WS Sentinel after a measured REST gap |
| P2 | Wave III/IV, remaining G-03 and Gate C | Owner decision first | To be assigned | DEFERRED / SEPARATE GATES | Stable daily use first |

The Owner authorized P1-A and P1-B to proceed in parallel with disjoint write sets following Neon WEB's offline acceptance of II-FIX at `766489c76ac86679d90ca128cbf32aa6248c0ba3`. Release, recurrence and daily-use readiness have separate acceptance gates.

Canonical delivery and acceptance criteria: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md).

### Completed development deliveries

| Package | Worker status / revision | Python 3.12 tests per install mode | Scope |
|---|---|---|---|
| I-1 | DELIVERED, b88baea | 936 | Sealed offline |
| I-2 | DELIVERED, 0ee6db1 | 970 | Sealed offline |
| I-3 | DELIVERED, 6f9783e | 1018 | Sealed offline |
| Wave I consolidation | COMPLETED, ff20718 | 1019 | Owner closed progression |
| II-A | COMPLETED, a780bbe | 1039 | Worker-reported; independent closure not verified |
| L2 fix | COMPLETED, a795203 | 74 focused | Neon ACCEPTED_WITH_BOUNDED_SCOPE. Owner foreground read-only FRESH is USER_SUPPLIED. |
| II-B1 | COMPLETED, 4ac46a5 | 1052 | 5/5 sealed. Sol HOLD_CORRECTIONS_REQUIRED (F01–F06) retained for original revision. |
| II-B2 | COMPLETED, 272ee55 | 1061 | 6/6 sealed; Neon ACCEPTED_OFFLINE, targeted 9/9 reproduced by Neon |
| II-C strategy core | COMPLETED, dccb047 | 1072 | 6/6 sealed. Neon ACCEPTED_OFFLINE, 10/10 targeted reproduced. Macro/sentiment and WS Sentinel deferred. |
| II-FIX B1 integration | COMPLETED, 766489c | 1091 | Neon ACCEPTED_OFFLINE, 25/25 targeted reproduced. F01–F06 closed offline and `run_radar.py` wiring default-off. |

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
| DOC-06 / DOC-07 and Wave H documentation lanes | Closed within their documentation scopes | No runtime or operational acceptance |

## 3. Global queue rules

- One accountable Controller per task; name the opposite WEB family as independent reviewer when QA is required.
- No duplicate dispatch, autonomous child-task dispatch, or automatic retry.
- A task proposal or prompt is not a dispatch. T3 launch/send/steer requires exact Owner confirmation for the task, executor, scope, and start mode.
- Use one writer per path. Parallel tasks require disjoint worktrees and write sets.
- Preserve all dirty, staged, untracked, and immutable evidence. Never reset, clean, stash, or overwrite unrelated work.
- Record Worker delivery, independent QA, Controller acceptance, and Owner authorization as separate states.
- A completed queue item does not authorize a follow-on task.

## 4. Current execution authority

P1-A is documentation and local commit closure. P1-B execution is governed by its separate Owner-authorized task and applicable grants. Live public recurrence, route extensions, provider disclosure, Feishu delivery, deployment, strategy activation and research require their applicable explicit scope. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, and `S9=DEFAULT_OFF`. Proactive AI remains default-off in the accepted runtime. No duplicate implementation or auto-dispatch.
