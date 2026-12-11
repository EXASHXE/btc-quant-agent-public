# QUANT v1.5 Core — Agent Instructions

## Architecture (4 Packages, Layered Acyclic DAG)
- `quant_runtime`: Runtime config, paths, and `quantctl` operator entrypoint (stdlib-only).
- `quant_transport`: Allowlisted Layer 1 public GETs, Layer 2 read-only account transport, TLS/clock/budget guards, shared SQLite/JSON plumbing.
- `quant_core`: Causal market admission, frozen B2 V1 kernel, multi-horizon regime/strategy runtime, portfolio risk, position guardian, and local journals (`quant` CLI).
- `quant_agent_bridge`: Read-only journal/context facade, V6.11 interactive Feishu cards, advisory V3/market review, outbox, and Hermes integration (`quant-bridge` CLI).

## Branch topology

- `main` carries the four-package Core Base.
- `research/foundation` stacks offline point-in-time research and the replay harness on the Base ABI.
- `docs/engineering` carries engineering and governance documentation.

## Hard Locks (Non-Negotiable)
- `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`.
- `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `production.card_update=false`.
- Layer 1 is public GET only; Layer 2 is local read-only signed GET allowlist only; Layer 3 trade execution is disabled.
- Never edit the 9 SHA-256 frozen files (`quant_core/{model,engine_v1,strategy_v1,risk_v1,normalize,usd_m,journal,reader}.py`, `quant_transport/clock.py`) or the 3 `test_v13_w1_core_source_pins` files (`multi_horizon_strategies.py`, `plan_manifest.py`, `regime_router_v2.py`).
- Preserve `quant_core.market_context` pure stdlib/zero-IO, `context_reader.py` stdlib-only, and `radar_snapshot.py` isolated.

## Data, Privacy & Causality Invariants
- Never use forming candles as completed setup/trigger evidence; preserve gaps, freshness, and provenance.
- No synthetic fallback in live mode; keep private account details out of Feishu and controller bundles by default.
- Market-side `EXECUTABLE` state is advisory only; zero autonomous order execution.

## Offline Verification
- Run all QA offline via `scripts/qa/run_offline.sh <pytest targets>` (blocks non-loopback network, writes JUnit/logs outside git).
- Never push, deploy to `/opt/quant`, `/etc/quant`, `/var/lib/quant`, `/var/cache/quant`, `/root/.hermes`, or touch `systemctl` without explicit Owner authorization.
