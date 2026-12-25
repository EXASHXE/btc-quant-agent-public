# QUANT — Operating Contract (Roles, Routing, R5 & QA)

**Effective · 2026-12-25 (V2.6).** Sole operational authority for role topology, tiered worker routing, zero-T3-quota fallback, worktree binding, R5 host protection, and stage-consolidated QA. Live commits and queue state live in [CURRENT_CONTEXT](../project/CURRENT_CONTEXT.md) and [ACTIVE_QUEUE](../project/ACTIVE_QUEUE.md); the four hard boundaries and default-allow offline R&D live in [AGENTS](../../AGENTS.md).

---

## 1. Structural Invariants

- **API layers:** Layer 1 public GET (allowlisted); Layer 2 private GET (default-locked); Layer 3 trade (`TRADE_MODE=DISABLED`; offline `SIMULATION` only).
- **Infra 2.0:** `packages/{quant_runtime,quant_transport,quant_core}` stay pure stdlib (zero third-party or `quant_research` imports); `5/5` frozen B2/clock files stay untouched; `apps/quant_api` binds `127.0.0.1`; OS push carries opaque correlation tokens only; AI stays read/draft-only (`WATCH`/`NO_SETUP` never promoted to `EXECUTABLE`).
- **Research platform & capital tiers:** `quant_research.studio` (`spawn + mmap` `workers=4-6` verified `0`-diff under R5 `flock`) is the canonical offline harness. Standard 3-tier capital convention: **`$5,000` primary acceptance / `$1,000` scaling / `$500` micro live-pilot** (`$500` skip alone is not an alpha veto).
- **Exogenous boundary (`S1-S4`):** S1 (Binance derivatives/flow) and S2 (PIT macro/US-equity/flows/calendar, `available_ms <= decision_ms`) are admissible in DEV backtests. **S4 (unstructured news/LLM semantics)** is strictly future read-only advisory (`Option C-lite`) and never a historical backtest input.
- **Public docs hygiene:** Exclude credentials, private account data, host-specific absolute paths, and private T3 URLs; keep all Markdown English-only (`scripts/validate_docs.py` must pass).

---

## 2. Active Role Topology & I/O Discipline

| Role | Identity | Scope & mandate |
|---|---|---|
| **Owner** | Project owner | Sets direction, priorities, and approves the four hard boundaries |
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | **Primary Local Controller** — Dual-Track execution, doc sync, T3 dispatch, Codex/Astra opposite-family QA |
| **Astra Local** | Local Codex `gpt-6.3-astra` | **Principal Architect** — periodic audits, design, AGY/Gemini opposite-family QA |
| **Neon WEB** | Gemini 4 Neon WEB | Unified Web/Mobile Controller — direct checks/ops via Desktop Commander, doc hygiene, remote T3 dispatch |
| **Sol WEB** | ChatGPT GPT-6.2 Sol WEB | Optional Web/Mobile Controller — same Dual-Track scope as `Neon WEB`; opposite-family QA for Gemini/AGY only |
| **Neon Windows** | Gemini 4 Neon Windows | Optional Dual-Track Controller executing locally via Bridge V4.1 |
| **T3 Local Workers** | Local T3 agents | Bounded local code, test, benchmark, and DEV backtest tasks (dispatched via task briefs) |

**Mandatory I/O discipline:**
- **Minimal critical input:** Load only Tier 1 startup docs (`AGENTS`, `CURRENT_CONTEXT`, `ACTIVE_QUEUE`), the single needed Tier 2 doc, and exact Tier 3 evidence. Never sweep `docs/archive/` or unrelated lanes by default.
- **First-principles output:** Lead with the verdict, root cause, or next action in sentence one. Cut straight to math, causality, economics, and invariants with zero defensive hedging or filler.
- **Evidence honesty:** Separate `DIRECTLY_INSPECTED` / `REPRODUCED_OFFLINE` from `WORKER_REPORTED` / `INFERRED`. Never treat self-review as independent QA.
- **Language:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural.

---

## 3. Execution Routing, Worktree Binding & R5 Host Protection

**Tiered AGY-first worker routing (`AGY-A -> AGY-B -> AGY-C`):**
- **Simple / mechanical** (small tests, glue, scripts, lint/doc fixes): **`gemini-helium`** (`medium`/`high`) on `AGY-A` (`antigravity`) or `AGY-B` (`agy_b`); `AGY-C` fallback `gemini-4-hydrogen`.
- **Moderate** (multi-file implementation under a clear contract): **`AGY-A gemini-pro-orchestrator-neon`** (opaque single ID, `AGY-A` only) or Neon-contracted **`gemini-helium`** (`high`/`xhigh`).
- **Complex / core** (core engines, parity/adjudication, multi-module architecture, complex DEV studies): **`gemini-4-neon`** (`high`/`xhigh`) across `AGY-A -> AGY-B -> AGY-C` (switch only on quota exhaustion).
- **Escalated — Astra (`codex / gpt-6.3-astra`):** Reserve for extreme-difficulty modeling/engineering, periodic audits, opposite-family QA of major AGY work, heterogeneous Swarm ideation, or explicit Owner request.
- **Heterogeneous Swarm rule:** Decouple proposal ideation (Neon on `AGY-B` + Astra on `Codex`, zero repo-core writes) from a single `Studio` validation runner enforcing immutable `R7` logging; run opposite-family QA on finalists only.
- **Direct Controller execution & zero-T3-quota fallback:** Execute small edits, glue, doc syncs, and quick verification directly without spawning a worker. When T3 quota is exhausted or unavailable, Web/Windows Controllers may execute bounded offline R&D and heavy replay/test tasks directly via Desktop Commander or Bridge V4.1 under outer R5 `flock`, marking new empirical results `PROVISIONAL` until consolidated opposite-family QA.
- **Standalone T3 threads:** Open one standalone top-level T3 thread per task (never subagents or `delegate_task`). Keep model and effort fixed per thread; prefer resuming an interrupted thread, otherwise hand off its verified checkpoint.

**T3 exact-baseline alignment (local/unpublished bases):**
1. Launch the T3 thread **idle** with `workspaceStrategy: {type: "worktree", baseRef, startFromOrigin: false}`.
2. Verify branch, `HEAD`, and clean status (`git status --porcelain=v1 -uall`).
3. If an unused clean branch landed on the wrong base, align via `git reset --keep <exact_base_sha>` and re-verify before sending the prompt. Never reset a dirty or active worker branch.

**R5 host protection (WSL):**
- **Light** (docs, lint, small unit tests, static reads): No lock needed.
- **Heavy** (full regressions, benchmarks, multi-year DEV backtests):
  - Acquire outer exclusive `flock` (`flock -x -w 180`) so only one heavy job runs across threads at a time.
  - Admission floor: `MemAvailable >= 640 MiB` (if `< 1200 MiB`, require `SwapFree >= 512 MiB`).
  - **Bounded intra-task multiprocessing (`3-6` workers):** `max_workers = min(6, max(1, (MemAvailable_MiB - 1536) // 700))` (`spawn + mmap`), pinning `OPENBLAS/OMP/MKL/NUMEXPR/ARROW/VECLIB/POLARS` threads to `1`.
  - Log worker count, peak RSS, and `host_oom_delta=0`; never bypass the lock or alter host memory/swap settings.
- **Critical** (production release/service changes): Exclusive `flock` + `MemAvailable >= 1200 MiB` + explicit Owner approval.

---

## 4. Proportionate QA, Read-Only Isolation & Deliverables

- **Routine work:** Passing automated offline tests, parity checks, and clean diffs suffice.
- **Stage-consolidated opposite-family QA** (`Neon` reviews `Codex/Astra`; `Astra Local` reviews `Gemini/AGY`): Reserve for major scientific claims, `J3`/confirmation candidates, complex core engines, stage closeouts, or explicit Owner request — consolidate into one stage QA brief rather than duplicating QA per micro-package.
- **QA read-only isolation & patch integration:** QA threads must keep source worktrees and sealed evidence bundles strictly read-only. Any QA remediation executes on isolated scratch copies and delivers sealed patches plus verification receipts (supplement pattern). Controllers integrate verified patches onto target branches, re-verify offline under R5 `flock`, and never overwrite prior sealed evidence in place.
- **Task prompt (substantial T3 work):** (1) objective & deliverables, (2) verified base SHA/branch/worktree & read-only inputs, (3) hard technical contract, (4) disjoint write set, (5) verification commands & R5 lock, (6) four hard boundaries & handoff format.
- **Worker handoff:** Exact commit/parent SHA, changed paths, commands/test counts/exit codes, key metrics, deviations, and limitations. Seal SHA-256 manifests for major empirical bundles only.
