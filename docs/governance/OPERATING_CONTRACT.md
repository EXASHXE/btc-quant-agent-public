# QUANT — Operating Contract (Boundaries, Roles, Routing & QA)

**Effective · 2026-12-23 (V2.4).** Sole authority for project boundaries, role topology, tiered T3 worker routing, T3 worktree dispatch, R5 host protection, `quant_research.studio` operational defaults, and proportionate QA. QUANT is a personal, local, noncommercial project: optimize for first-principles clarity, real outcomes, and execution velocity — zero defensive bureaucracy.

---

## 1. Four hard boundaries & default-allow offline R&D

**Tier 1 — Explicit Owner confirmation required (and nothing else):**
1. **Sealed Holdout & Promotion:** Temporal Holdout `>= 2026-05-01 UTC` stays locked and unread. `configs/research_registry.json` ([RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md)) governs runtime eligibility; offline passes never promote a strategy.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `S9=DEFAULT_OFF`, frozen B2 and V6.11 UI. No live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or commit secrets, keys, HMAC signatures, tokens, or private identifiers. Layer 2 read-only private account reads remain default-locked absent explicit instruction.
4. **External Publication:** Never `git push` or publish externally without explicit Owner instruction.

**Tier 2 — Default-allow local offline R&D:** Under Owner direction in conversation, execute directly without grant JSONs, multi-stage sign-offs, or invented safety caps: code edits, local integration/commits, offline tests/benchmarks, data inspection, and exposed DEV (`[2021-12-01, 2026-05-01) UTC`) backtests/fits in isolated worktrees.

**Structural invariants:**
- API layers: Layer 1 public GET (allowlisted); Layer 2 private GET (default-locked); Layer 3 trade (`DISABLED`; offline `SIMULATION` only).
- INFRA-2.0: `packages/{quant_runtime,quant_transport,quant_core}` stay pure stdlib (zero `quant_research` imports); `apps/quant_api` binds `127.0.0.1`; OS push carries opaque IDs only; AI stays read/draft-only (`WATCH`/`NO_SETUP` never promoted to `EXECUTABLE`).
- Public docs exclude credentials, private account data, host-specific absolute paths, and private T3 thread URLs.
- Preserve negative results, closed identities, and immutable trial accounting (`M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Canonical research platform & capital tiers:** `quant_research.studio` (`adb1c4c` over `13f170f`, `studio-1-r3.2`, **`ACCEPTED_OFFLINE`** via independent Neon opposite-family QA) is the canonical offline research harness, closing QA P2-2 via `spawn + mmap` concurrency (`workers=4–6` verified `0`-diff vs `workers=1`, zero Python 3.13 fork warnings, `host_oom_delta=0`, empirical per-stage/universe RSS reservations and `VmHWM` reporting) under R5 `flock`. All L2/L3 evaluations use the Owner's 3-tier capital convention: **`$5,000` primary objective acceptance / `$1,000` intermediate scaling / `$500` micro live-pilot (shadow-replacement)** (`$500` skip alone is not an alpha veto).
- **Exogenous information boundary (`S1–S4`):** S1 (existing Binance derivatives/flow fields) and S2 (light PIT macro, US-equity, stablecoin/ETF flow, and objective FOMC/CPI/NFP calendar feeds via `studio/data/exogenous.py`) are admissible for causal offline backtests (`available_ms <= decision_ms`, `< 2026-05-01 UTC`). **S4 (unstructured news/LLM event semantics)** is strictly reserved for future advisory analysis (`Infra 2.0` Option C-lite / forward-only context) and is **never** admitted as a historical DEV backtest strategy input.

---

## 2. Active role topology & I/O discipline

Primary control and architecture run locally in T3 (`Neon Local` + `Astra Local`), with `Neon WEB` and `Sol WEB` as optional Web/mobile Controllers:

| Role | Identity | Scope & mandate |
|---|---|---|
| **Owner** | Project owner | Sets direction, priorities, and approves the four hard boundaries |
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | **Primary Local Controller** — day-to-day Infra & Research execution, doc maintenance, T3 dispatch, and opposite-family QA of Codex/Astra deliverables |
| **Astra Local** | Local Codex `gpt-6.3-astra` | **Architect** — periodic audits, global planning, design, and opposite-family QA of Gemini/AGY major work |
| **Neon WEB** | Gemini 4 Neon WEB | Unified Web/Mobile Controller (Strategy Research & Infra) — lightweight review, doc/evidence hygiene, and remote dispatch |
| **Sol WEB** | ChatGPT GPT-6.2 Sol WEB | Optional Web/Mobile Controller — same Dual-Track scope as `Neon WEB`; independent QA only across model families |
| **T3 Local Workers** | Local T3 agents | Execute bounded local code, test, benchmark, and DEV backtest tasks autonomously within scope (dispatched via task briefs; no separate worker bootstrap file) |

There is no separate Web Worker role. Web Controllers may perform bounded direct checks or edits under Owner direction; delegated execution goes to standalone local T3 workers.

**Mandatory I/O discipline (all roles):**
- **4-tier minimal input ([INDEX](../INDEX.md)):** Load only Tier 1 startup files (`AGENTS.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`), the single needed Tier 2 lane/contract doc, and exact Tier 3 evidence (`PROJECT_STATE.md` -> target `evidence/<PKG>/`). Never load Tier 4 (`docs/archive/`, full `DECISION_LOG.md`) or unrelated lanes by default.
- **First-principles, incisive output:** Lead with the conclusion, root flaw, or decision in sentence one. Cut straight to math, causality, economics, and invariants with zero defensive disclaimers or invented gates.
- **Evidence honesty:** Strictly separate `DIRECTLY_INSPECTED` / `REPRODUCED_OFFLINE` from `WORKER_REPORTED` / `INFERRED`. Never fabricate passes or present self-review as independent QA.
- **Language:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural (`UI-01`-`UI-06`).

---

## 3. Execution routing, T3 worktree binding & R5 host protection

**Worker routing & dispatch (tiered AGY-first routing; account order `AGY-A` -> `AGY-B`):**
- **Simple / mechanical tasks** (small tests, glue, config/deploy scripts, routine lint/doc fixes): Dispatch directly to **`gemini-helium`** (`medium`/`high`) on `AGY-A` (`antigravity`) or `AGY-B` (`agy_b`).
- **Moderate tasks not requiring end-to-end Neon** (multi-file implementation or routine fixes under a clear contract): Use either (a) **`gemini-pro-orchestrator-neon`** on `AGY-A` only *(opaque single model ID — T3 exposes no `exec` sub-model option, and `AGY-B` do not list it)*, or (b) explicit **Neon-orchestrated / Helium-executed** dispatch where the `Neon` Controller fixes the hard contract and acceptance checks and dispatches **`gemini-helium`** (`high`/`xhigh`) on `AGY-A` or `AGY-B`.
- **Complex / core tasks** (core engines, S3 parity/adjudication, multi-module architecture, complex DEV studies): Dispatch end-to-end **`gemini-4-neon`** (`high`/`xhigh`) across `AGY-A -> AGY-B` (one AGY account at a time; switch only on quota exhaustion).
- **Escalated T3 worker — Astra (`codex / gpt-6.3-astra`):** Reserve for extreme-difficulty modeling/engineering tasks, periodic audits, opposite-family QA of major AGY deliverables, heterogeneous Swarm ideation tracks (`high`/`xhigh`), or explicit Owner request.
- **Heterogeneous Research Swarm routing (`PKG-STUDIO-SWARM-R1`, Charter V1.1):** Strictly decouple proposal ideation from `Studio` execution. Route all Neon Swarm roles to **`AGY-B` (`agy_b`)** — three high-freedom brainstormers (`SWARM-R1-BRAIN-N1` `xhigh`, `N2`/`N3` `high`/`xhigh`) plus one single Validation Pipeline Manager (`SWARM-R1-VAL-MGR` `medium`) — paired with one cross-family **`Codex` (`gpt-6.3-astra` `high`/`xhigh`)** brainstormer & adversarial reviewer (`SWARM-R1-BRAIN-A1`). Brainstormers emit proposal-only `Type A` (Standalone Sleeve) and `Type B` (Pluggable Module) cards (zero repo-core writes, zero R5 lock); `SWARM-R1-VAL-MGR` is the sole Studio execution channel enforcing the Six Hard Anti-Overfitting & Risk Rules, Controlled Sub-Factor Salvage, `Stage 2.5` cross-track component synthesis, and two-wave depth cadence (Round 1 broad screen -> Round 2 deep surgery on partial survivors) in [STEP42_POST_R1_RESEARCH_PLAN](../project/STEP42_POST_R1_RESEARCH_PLAN.md). Finalist opposite-family QA (`Astra Local`) triggers selectively for Top 1–3 candidates only.
- **Direct Controller execution:** Small edits, glue, doc syncs, and quick verification run directly without spawning a T3 worker.
- **Standalone T3 conversations:** Open a new standalone top-level T3 thread per new task; never use subagents or `delegate_task` as the task runner. Keep model and reasoning effort fixed per thread; stagger parallel launches. For an interrupted task, prefer resuming its original thread; otherwise verify its worktree/artifacts and hand off the verified checkpoint.

**T3 exact-baseline alignment (local/unpublished bases):**
1. Launch the T3 thread **idle** with `workspaceStrategy: {type: "worktree", baseRef, startFromOrigin: false}`.
2. Verify branch, `HEAD`, and clean status (`git status --porcelain=v1 -uall`).
3. If an unused clean branch landed on the wrong base, align via `git reset --keep <exact_base_sha>` and re-verify before sending the prompt. Never reset a dirty or active worker branch.

**R5 host protection (8 GB WSL):**
- **Light** (docs, lint, small unit tests, static reads): No lock needed.
- **Heavy** (full regressions, benchmarks, multi-year DEV backtests):
  - Acquire outer exclusive `flock` (`flock -x -w 180`) so only one heavy T3 job runs across threads at a time.
  - Admission floor: `MemAvailable >= 640 MiB` (if `< 1200 MiB`, require `SwapFree >= 512 MiB`).
  - **Bounded intra-task multiprocessing (`3-6` workers):** Inside the single `flock`-held job, independent shards may use `ProcessPoolExecutor` up to `max_workers = min(6, max(1, (MemAvailable_MiB - 1536) // 700))` (`1.5 GiB` headroom, `700 MiB/worker`).
  - **Per-worker thread pin:** `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1`.
  - Pair fast vectorized/`float64` sweeps with sampled or finalist exact `Decimal` `lifecycle.py` parity checks; log worker count, peak RSS, and `OOM=0`. Never bypass the lock or alter host memory/swap settings.
- **Critical** (production release/service changes): Exclusive `flock` + `MemAvailable >= 1200 MiB` + explicit Owner approval.

---

## 4. Proportionate QA & lean deliverables

- **Routine work:** Passing automated tests, parity checks, and clean diffs suffice.
- **Formal opposite-family QA** (`Neon` reviews `Codex/Astra`; `Astra Local` reviews `Gemini/AGY`): Reserve for major scientific claims, S3 confirmation candidates, complex core engines, production cutovers, or explicit Owner request.
- **Task prompt (substantial T3 work):** (1) objective & deliverables, (2) verified base SHA/branch/worktree & exact read-only inputs, (3) hard technical contract, (4) disjoint write set & autonomy, (5) verification commands & R5 lock, (6) four hard boundaries & handoff format.
- **Worker handoff:** Exact commit/parent SHA, changed paths, commands/test counts/exit codes, key metrics, deviations, and limitations. Seal SHA-256 manifests for major empirical bundles only.
