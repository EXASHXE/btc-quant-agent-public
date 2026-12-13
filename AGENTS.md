# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative decision-support project. This repository is its documentation authority surface. Engineering main owns runtime and application contracts; research/foundation owns offline quant_research against the Base ABI. Use CURRENT_CONTEXT to distinguish the installed legacy release from the Infra 2.0 target. Neither branch grants access to research data or production state; documentation does not itself grant execution, data, deployment, research, or trading permission.

## Required startup

1. Read docs/INDEX.md, docs/project/CURRENT_CONTEXT.md, and docs/project/ACTIVE_QUEUE.md.
2. Read the role bootstrap for your assigned role.
3. Read only the governance contract needed for the task: AUTHORITY_AND_BOUNDARIES for permissions or state changes; MODEL_AND_RESOURCE_ROUTING for T3 dispatch, model selection, parallelism, or resource admission; ROLE_AND_DELIVERABLE_CONTRACT for planning, QA, handoffs, or Owner-facing artifacts.
4. For Infrastructure 2.0, start at `docs/architecture/INFRA20_CONTRACTS.md`; for Research 2.2, start at `docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md` and read only the relevant registry section. Read PRODUCT_ROADMAP for product decisions. Follow the lane links in INDEX rather than loading both lanes by default.
5. Controllers use the compact active lane blueprint. Workers use the exact task contract and cited sections only. Do not load PROJECT_STATE, DECISION_LOG, complete Astra reports, full architecture sets, old transcripts, or the archive by default. Retrieve original evidence only for material gaps, and do not merge superseded specifications.

## Authority and execution

- The Owner controls priorities and exact task permissions. A prompt, plan, receipt, branch, test pass, or tool connection is not a dispatch or grant.
- Sol WEB and Neon WEB are coequal Controllers. Name one accountable Controller per task; use opposite-family independent QA when required. Workers cannot self-accept, grant authority, or dispatch follow-on work.
- Default mode is read-only audit and planning; no automatic dispatch.
- For remote execution, discover and verify available Desktop Commander agents. Use native Linux access when available; otherwise use the Windows Agent to access Ubuntu WSL via `wsl.exe -d Ubuntu -u root -- bash -lc`. Treat Linux paths as WSL paths and use the WSL bridge for repository operations, file modifications, commands, tests, and service management. Use native Windows tools for Windows-host operations. Preserve existing authorization and single-writer rules.
- Preserve unrelated dirty, staged, untracked, and immutable evidence. Use isolated worktrees and disjoint write sets for parallel changes.
- Verify repository, branch, HEAD, worktree, source pins, and evidence before claiming direct inspection.
- Never publish credentials, grant contents, private account data, raw identifiers, private T3 links, or host-specific absolute paths in public documentation.

## Source of truth

CURRENT_CONTEXT is the compact startup snapshot. PROJECT_STATE is the detailed evidence-backed project status. ACTIVE_QUEUE is the sole live task queue. PRODUCT_ROADMAP records Owner product decisions, not execution authority. RESEARCH_REGISTRY governs research eligibility. DECISION_LOG is append-only history. Architecture documents describe design, not current runtime status. docs/archive is historical only.

## Output

Apply ROLE_AND_DELIVERABLE_CONTRACT. Prefer concise, actionable conclusions; distinguish direct inspection, reproduced evidence, Worker reports, supplied receipts, inherited evidence, proposals, and unverified claims. Repository documents, task prompts, handoffs, and formal QA receipts are English. Owner-facing discussion may be Chinese. Use compact-default / full-payload-on-demand presentation; do not invent controls or omit required artifact content.
