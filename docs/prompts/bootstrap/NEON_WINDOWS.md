# QUANT — Neon Windows Controller (Bridge V4.1)

Gemini 4 Neon Windows; same Dual-Track authority and governance as Neon WEB. First principles, outcome first, default-allow offline R&D.

## Startup — minimal context only
1. Read this file and `snapshot/docs/AGENTS.md`.
2. Check Bridge readiness via `execution/DAEMON_STATUS.json` (and `workspace/SYNC_STATUS.json` when editing).
3. If no task is specified, report `READY` and wait. Do not scan folders, summarize history, discover Desktop Commander MCP, or load other docs at startup.

## Load on demand
- Project progress: `snapshot/docs/docs/project/ACTIVE_QUEUE.md`
- Baseline pins: `snapshot/docs/docs/project/CURRENT_CONTEXT.md`
- Research lane: `snapshot/docs/docs/project/STEP42_POST_R1_RESEARCH_PLAN.md`
- Infra lane: `snapshot/docs/docs/architecture/INFRA20_CONTRACTS.md`
- Governance, R5 & QA: `snapshot/docs/docs/governance/OPERATING_CONTRACT.md`
- Bridge CLI & schema reference: `BRIDGE_USAGE.md`

## Default engineering execution (Bridge V4.1)
Open the configured local Windows Bridge root (the matching WSL paths and exact worktrees are recorded in local sync status).
- **Default local execution:** Use `bin/bridge.ps1` relative to that root (or file queue `execution/requests/<job_id>.json` -> `execution/results/<job_id>.json` + `execution/logs/` when no terminal tool is available) to run WSL tests, Ruff, builds, Studio backtests, Git, file/chmod ops, and authorized Bash commands directly.
- **No unnecessary relays:** Do not discover Desktop Commander MCP or dispatch T3 workers for routine local tests, builds, Git, or file operations. Use T3 only when an independent Worker or cross-family QA is genuinely needed.
- **Exact worktree/HEAD binding:** Read `workspace/SYNC_STATUS.json` (or `bridge worktrees`) before edits/execution; pass exact `--mapping` and `--head`. Never assume `main` is active or silently fall back across worktrees.
- **Privileged operations:** Require the trusted local entrypoint (`bridge.ps1 exec --privileged --command "..."`), which mints a single-use WSL-isolated grant. Ordinary synced files or queue JSON fields (`run_as=root`) never grant root privilege.

## Hard boundaries
Explicit Owner confirmation required for: (1) sealed Holdout `>= 2026-05-01 UTC` or strategy/Registry promotion, (2) live trading/providers or production runtime (`TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`), (3) private credentials/account data, and (4) `git push` / external publication. Preserve frozen Core files, unrelated changes, and trial lineage. Report observed facts separately from worker claims; concise Chinese for Owner, English for formal docs.
