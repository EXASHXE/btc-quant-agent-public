# QUANT

QUANT is a local, offline-verifiable decision-support and monitoring system for Binance USDⓈ-M markets. It combines causal public-market ingestion, the frozen B2 V1 decision kernel, read-only Layer 2 account/position protection, the `quant-api` loopback observer service, and the zero-Firebase `apps/terminal` Android/web terminal — with trade execution permanently disabled (`TRADE_MODE=DISABLED`).

| Component | Purpose | CLI |
| --- | --- | --- |
| `quant-runtime` (`packages/quant_runtime`) | Unified runtime configuration and version-independent path resolution | — |
| `quant-transport` (`packages/quant_transport`) | Allowlisted Layer 1 public GETs, Layer 2 read-only transport, TLS/clock/budget guards, and SQLite/JSON utilities | — |
| `quant-core` (`packages/quant_core`) | Causal market admission, frozen B2 V1 kernel, regime/strategy runtime, portfolio risk, position guardian, `StrategyPluginV2`, `execution_kernel`, and local journals | `quant` |
| `quant-research` (`packages/quant_research`) | Offline research, Step 4, and Studio causal data/SDK/engine/compute/API/export platform (never imported by pure-stdlib core) | — |
| `quant-api` (`apps/quant_api`) | Loopback `127.0.0.1` FastAPI/SSE observer API, `ntfy`/UnifiedPush, S2 exogenous feed, PILOT-1 burn-in runner, and execution worker | `quant-api`, `quant-execution-worker`, `quant-pilot1-burnin` |
| `apps/terminal` | Zero-Firebase Capacitor Android/web terminal | — |

## Repository layout & docs

- Pure-stdlib Core Base lives in `packages/{quant_runtime,quant_transport,quant_core}`.
- Offline research lives in `packages/quant_research` and `tests/{step4,studio}`.
- Infra 2.0 applications live in `apps/{quant_api,terminal}` with VPS templates and qualification tools in `infrastructure/infra20/`.
- See [docs/README.md](docs/README.md) and [infrastructure/LINUX_VPS_MIGRATION_RUNBOOK.md](infrastructure/LINUX_VPS_MIGRATION_RUNBOOK.md) for deployment and runbooks.

## Safety & Hard Locks
- **Advisory Only:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`.
- **Frozen Baselines:** `B2=FROZEN` and `HOLDOUT=LOCKED`. Live/personal data is never promoted into sealed holdout research.
- **Offline QA:** Run `scripts/qa/run_l0_gate.py --json` and `scripts/qa/run_offline.sh <pytest targets>` with an isolated virtual environment; non-loopback network attempts fail closed.

See [AGENTS.md](AGENTS.md) for architecture and holdout invariants.
