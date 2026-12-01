# QUANT v1.0 — Active Queue

**As of:** 2026-12-01 UTC  
**Queue status:** Wave I Package I-1 running · Owner-approved isolated synthetic-test scratch in use · 139 targeted tests PASS · full offline suite in progress · I-2/I-3 not dispatched

This is the only live task queue. Project status remains in [PROJECT_STATE.md](PROJECT_STATE.md).

## 1. Active work

| Priority | Task | Accountable Controller | Independent reviewer | State | Next valid action |
|---|---|---|---|---|---|
| P0 | Wave I Package I-1 — monitoring, multi-symbol, Keep-Alive and Event Bus | Gemini 4 Neon WEB | Gemini 4 Neon WEB (opposite family to Codex) | RUNNING / FULL_OFFLINE_SUITE_IN_PROGRESS | Wait for the final full-suite results and sealed Worker handoff; do not duplicate or restart the worker |
| P1 | Wave I Package I-2 — event-driven LLM evaluation | Not assigned | Opposite WEB family | NOT_DISPATCHED / DEPENDS_ON_I1 | Wait for I-1 offline acceptance and a separate task authorization |
| P1 | Wave I Package I-3 — read-only account context | Not assigned | Opposite WEB family | NOT_DISPATCHED / LOCKED | Keep AccountContextV1 at UNAVAILABLE_LOCKED until separate Layer 2 Owner authorization |
| P2 | G-03 Gateway reliability reconciliation | Owner / Controller to be named | Opposite WEB family | RECONCILIATION OPEN | Reconcile accepted Wave 3 evidence; no unit/config/service edits |
| P2 | Gate C recurrence/stability | Owner decision first | Opposite WEB family | DEFERRED / UNAUTHORIZED / NOT RUN | Reconsider only after applicable Gate B acceptance and a separate Owner decision |

## 2. Closed lanes — no follow-on implied

| Lane | Disposition | Limit |
|---|---|---|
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

The only active execution authority recorded here is the exact Owner-authorized offline I-1 development task. The Owner approved private temporary scratch for synthetic pytest only; sealed reports remain in the authorized Wave I evidence directory. No I-2/I-3 dispatch, service operation, live market/model/Feishu call, private-account read, research rerun, Holdout access, Gate B/C execution, strategy activation, or trade is authorized.
