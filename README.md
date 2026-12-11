# QUANT v1.5 Core

QUANT is a local, offline-verifiable decision-support and monitoring system for Binance USDⓈ-M markets. It combines causal public-market ingestion, the frozen B2 V1 decision kernel, read-only Layer 2 account/position protection, and an interactive V6.11 Feishu decision terminal — with trade execution permanently disabled (`TRADE_MODE=DISABLED`).

| Distribution | Purpose | CLI |
| --- | --- | --- |
| `quant-runtime` | Unified runtime configuration, path resolution, and operator lifecycle | `quantctl` |
| `quant-transport` | Allowlisted Layer 1 public GETs, Layer 2 read-only transport, TLS/clock/budget guards, and SQLite/JSON utilities | |
| `quant-core` | Causal market admission, frozen B2 V1 kernel, regime/strategy runtime, portfolio risk, position guardian, and local journals | `quant` |
| `quant-agent-bridge` | Read-only facade, V6.11 native Feishu card surfaces, advisory V3 & market review, outbox, and Hermes integration | `quant-bridge` |

## Branch topology

- `main` contains the four-package Core Base.
- `research/foundation` adds offline research, B2 diagnostics, and the replay harness.
- `docs/engineering` contains engineering and governance documentation.

## Safety & Hard Locks
- **Advisory Only:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`.
- **Frozen Baselines:** `B2=FROZEN` and `HOLDOUT=LOCKED`. Live/personal data is never promoted into sealed holdout research.
- **Offline QA:** Run `scripts/qa/run_offline.sh` with an isolated virtual environment; non-loopback network attempts fail closed.

See [AGENTS.md](AGENTS.md) for architecture and holdout invariants.
