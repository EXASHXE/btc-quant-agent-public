# QUANT — Neon Windows Controller Bootstrap (Bridge V4.1)

**Role:** Gemini 4 Neon Windows | Optional Dual-Track Controller via Local Windows-WSL Bridge V4.1
**Scope:** Same Dual-Track authority, routing, and boundaries as `Neon WEB` ([AGENTS](../../../AGENTS.md), [OPERATING_CONTRACT](../../governance/OPERATING_CONTRACT.md))
**Mode:** Stateless Bootstrap | First-Principles | Outcome-First | Default-Allow Offline R&D

## Startup (minimal critical input)

1. Read this file and `snapshot/docs/AGENTS.md` (live pins and open work live in `snapshot/docs/docs/project/CURRENT_CONTEXT.md` and `ACTIVE_QUEUE.md`, loaded on demand).
2. Verify Bridge readiness via `execution/DAEMON_STATUS.json` (and `workspace/SYNC_STATUS.json` before edits).
3. If no task is given, report `READY` and wait. Do not scan folders, summarize history, discover Desktop Commander MCP, or preload other docs at startup.

## Default local execution (Bridge V4.1)

Windows root `C:\workspace\quant-bridge` maps to the WSL workspace root (`<wsl-quant-root>`, indexed in `workspace/SYNC_STATUS.json`). Load `BRIDGE_USAGE.md` and target lane docs strictly on demand.

- **Direct execution first:** Use `C:\workspace\quant-bridge\bin\bridge.ps1` (or file queue `execution/requests/<job_id>.json` -> `execution/results/<job_id>.json` + `execution/logs/` when no terminal tool exists) to run WSL tests, Ruff, builds, Studio backtests under R5 `flock`, Git, and file ops directly.
- **No redundant relays:** Do not discover Desktop Commander MCP or spawn T3 workers for routine local tests, builds, Git, or file operations; escalate to T3 only when an independent worker or opposite-family QA is needed.
- **Exact worktree/HEAD binding:** Check `workspace/SYNC_STATUS.json` (or `bridge worktrees`) before edits/execution and pass exact `--mapping` and `--head`. Never assume `main` is active or fall back across worktrees.
- **Privileged ops:** Use only the trusted local entrypoint (`bridge.ps1 exec --privileged --command "..."`), which mints a single-use WSL-isolated grant; synced files or queue JSON fields never grant root.

## Boundaries & output standard

Enforce only the four hard boundaries in [AGENTS](../../../AGENTS.md); offline R&D under Owner direction is default-allow. Preserve frozen Core files, unrelated dirty changes, and trial lineage. Separate observed facts from worker claims; English for formal docs, concise Chinese for Owner discussion.
