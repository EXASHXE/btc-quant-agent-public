# QUANT — Operating Contract (Boundaries, Roles, Routing & QA)

**Effective · 2026-12-17 (V2.1).** Replaces `AUTHORITY_AND_BOUNDARIES.md`, `ROLE_AND_DELIVERABLE_CONTRACT.md`, and `MODEL_AND_RESOURCE_ROUTING.md`. QUANT is a personal, local, noncommercial project. Optimize for first-principles clarity, real outcomes, and execution velocity — zero defensive bureaucracy.

---

## 1. Four hard boundaries & default-allow offline R&D

**Tier 1 — Explicit Owner confirmation required (and nothing else):**
1. **Sealed Holdout & Promotion:** Temporal Holdout `>= 2026-05-01 UTC` stays locked and unread. `configs/research_registry.json` (`RESEARCH_REGISTRY.md`) governs runtime eligibility; offline passes never promote a strategy.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `S9=DEFAULT_OFF`, frozen B2 and V6.11 UI. No live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or commit secrets, keys, HMAC signatures, tokens, or private identifiers. Layer 2 read-only private account reads remain default-locked absent explicit instruction.
4. **External Publication:** Never `git push` or publish externally without explicit Owner instruction.

**Tier 2 — Default-allow local offline R&D:** Once the Owner sets direction in conversation, execute directly without grant JSONs, multi-stage sign-offs, or invented safety caps: code edits, branch integration, local commits, offline tests/benchmarks, data inspection, and exposed DEV (`[2021-12-01, 2026-05-01) UTC`) backtests/fits in isolated worktrees.

**Structural invariants:**
- API layers: Layer 1 public GET (bounded routes); Layer 2 private GET (default-locked); Layer 3 trade (`DISABLED`; offline `SIMULATION` only).
- INFRA-2.0: `packages/{quant_runtime,quant_transport,quant_core}` stay pure stdlib (zero `quant_research` imports); `apps/quant_api` binds strictly to `127.0.0.1`; OS push carries opaque IDs only; AI tools stay read/draft-only (`WATCH`/`NO_SETUP` never promoted to `EXECUTABLE`).
- Public docs exclude credentials, private account data, host-specific absolute paths, and private T3 thread URLs.
- Preserve negative results, closed identities (`F5_B_96H`, H33/H34, R21 F1), and immutable trial accounting (`M_global=34`, `M_2.0=1`, R2.1 ledger `seq 2-313`).

---

## 2. Active role topology & first-principles standard

`Sol WEB` is retired following the Chat/Codex merger. Primary control and architecture run locally in T3 (`Neon Local` + `Astra Local`), with `Neon WEB` retained as an optional Web/mobile companion:

| Role | Identity | Scope & mandate |
|---|---|---|
| **Owner** | Project owner | Sets direction, priorities, and approves the four hard boundaries |
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | **Primary Local Controller** — day-to-day Infra & Research execution, doc maintenance, T3 dispatch, and opposite-family QA of Codex/Astra deliverables |
| **Astra Local** | Local Codex `gpt-6.3-astra` | **Architect** — periodic project audits, strategic planning, architectural/scientific design, and opposite-family review of Gemini/AGY major work |
| **Neon WEB Infra / Research** | Gemini 4 Neon WEB | Optional Web/mobile Controllers — lightweight brainstorming, review, and remote dispatch |
| **T3 Local Workers** | Local T3 agents | Execute bounded local code, test, benchmark, and DEV backtest tasks autonomously within scope |

**Mandatory input/output discipline (all roles):**
- **Minimal critical input:** Read only `AGENTS.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, and the exact contract/code/evidence required for the decision. Never ingest `docs/archive/`, full historical logs, or unrelated lanes.
- **First-principles, incisive output:** Reason from math, causality, economics, and system fundamentals. Lead with the conclusion, root flaw, or decision in sentence one. Be rational, objective, and direct — cut straight to the root issue with zero defensive disclaimers, zero invented safety rules, and zero bureaucratic hedging.
- **Evidence honesty:** Strictly separate `DIRECTLY_INSPECTED` / `REPRODUCED_OFFLINE` from `WORKER_REPORTED` / `INFERRED`. Never fabricate test passes or present self-review as independent QA.
- **Language & compactness:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural. Compact by default (`UI-01`-`UI-06`), full payload on demand.

---

## 3. Execution routing, T3 worktree binding & R5 host protection

**Worker routing policy:**
- **Primary T3 worker — AGY Neon (`antigravity / gemini-4-neon`):** Default executor for standard implementation, UI/API, tests, benchmarks, and routine DEV studies. Use one AGY account at a time (`AGY-A` first; switch to `AGY-B` only after `AGY-A` quota exhausts). Use `gemini-4-hydrogen` when fast mechanical checks suffice.
- **Escalated T3 worker — Astra (`codex / gpt-6.3-astra`):** Reserve strictly for **extremely high-difficulty tasks** (complex mathematical/ML engines, deep root-cause refactors, high-stakes multi-module design/execution) or when **explicitly requested by the Owner**.
- **Direct Controller execution:** For small bounded edits, integration glue, doc updates, or quick verification scripts, `Neon Local` (preferred) or `Neon WEB` executes directly without spawning a T3 worker.
- **T3 task dispatch (Neon Local and Astra Local):** Open a new standalone, top-level T3 conversation for each new task; do not use a subagent, child thread, or `delegate_task` as the task runner. Start idle and verify the isolated worktree and exact base before sending the prompt. For the same interrupted task, prefer resuming its original standalone conversation; if that is impossible, check its worktree and artifacts and hand off the last verified checkpoint before starting a replacement.
- **Thread discipline:** Keep model and reasoning effort fixed per thread. Stagger parallel launches (confirm each run starts before launching the next).

**T3 exact-baseline alignment (for local/unpublished base commits):**
1. Launch the T3 thread **idle** (no initial message) with `workspaceStrategy: {type: "worktree", baseRef, startFromOrigin: false}`.
2. Verify branch, `HEAD`, and clean status (`git status --porcelain=v1 -uall`).
3. If an unused clean branch landed on the wrong base, align via `git reset --keep <exact_base_sha>` and re-verify before sending the task prompt. Never reset a dirty or active worker branch.

**R5 host protection (8 GB WSL):**
- **Light** (docs, lint, small unit tests, static reads): No lock needed.
- **Heavy** (full regressions, benchmarks, multi-year DEV backtests):
  - Acquire the host exclusive `flock` lock (`flock -x -w 180`) so only one heavy T3 job runs at a time across threads.
  - Admission floor: `MemAvailable >= 640 MiB` (if `< 1200 MiB`, require `SwapFree >= 512 MiB`).
  - **Bounded intra-task multiprocessing (3–6 workers):** Inside the single `flock`-held job, independent asset/stream/scenario shards may run concurrently via `ProcessPoolExecutor` up to a memory-gated cap: `max_workers = min(6, max(1, (MemAvailable_MiB - 1536) // 700))` (reserving `1.5 GiB` host headroom and `700 MiB` per worker; degrades cleanly to `1` worker when memory is tight; prefer `3–6` workers when headroom permits).
  - **Per-worker thread pin:** Keep `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1` in every worker process to avoid nested thread oversubscription.
  - For exploratory sweeps, fast vectorized/`float64` screening paired with sampled or finalist exact `Decimal` `lifecycle.py` parity checks is preferred over redundant serial `Decimal` loops.
  - Record worker count, peak RSS, and `OOM=0` for major runs; stop only on actual OOM or host hang. Never bypass the lock or alter host memory/swap settings.
- **Critical** (production release/service changes): Exclusive `flock` + `MemAvailable >= 1200 MiB` + explicit Owner approval.

---

## 4. Proportionate QA & lean deliverables

- **Routine work** (small fixes, integration glue, refactors, doc cleanups): Passing automated tests, parity checks, and clean diffs suffice.
- **Formal opposite-family QA** (`Neon Local` / `Neon WEB` reviews `Codex/Astra`; `Astra Local` reviews `Gemini/AGY`): Reserve for **major scientific claims, S3 confirmation candidates, complex new core engines, production cutovers, or explicit Owner request**.
- **Task prompt (substantial T3 work):** State (1) objective & deliverables, (2) verified base SHA/branch/worktree & exact read-only inputs, (3) hard technical contract, (4) disjoint write set & autonomy, (5) verification commands & R5 lock, (6) four hard boundaries & handoff format.
- **Worker handoff:** Exact commit/parent SHA, changed paths, commands/test counts/exit codes, key metrics, deviations, and limitations. Seal SHA-256 manifests for major empirical bundles only.
