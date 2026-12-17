> ARCHIVED HISTORICAL DOCUMENT — Folded into docs/architecture/SYSTEM_OVERVIEW.md on 2026-12-17. Not current instructions.

# Runtime Data-Domain Consolidation

**Status:** `IMPLEMENTED_AND_DEPLOYED` (`main` & `origin/main` at `f0e8e9e`, installed release `v1.3.0-runtime-f0e8e9e`).  
**Baseline:** Four-package Core Base `f0e8e9e` (`quant_runtime`, `quant_transport`, `quant_core`, `quant_agent_bridge`). Offline `quant_research` on `research/foundation` remains physically isolated from production state.

## 1. Consolidated 9-Domain Production SQLite Topology

Commit `f0e8e9e` (`feat(r5): consolidate 23 runtime SQLite stores into 9 domain databases`) reduced the 23 non-Sandbox, non-historical production SQLite files down to **9 active domain databases** while strictly preserving trust, privacy, durability, and systemd permission boundaries. Sixteen retired pre-consolidation SQLite files were archived under `archive/data-consolidation-20261211T111406Z/` in the runtime state root for rollback custody.

| Domain | Active SQLite Path (relative to runtime state root) | App ID / Scope | Boundary & Isolation Rule |
|---|---|---|---|
| Public decision evidence | `operator/decision.sqlite` | Authoritative B2/Radar decision ledger | Separate authoritative identity and B-01 lineage; never merged with delivery or private stores. |
| Public market evidence | `operator/market_evidence.sqlite` | Authoritative venue receipts & publications | Separate authoritative evidence store and journal checkpoint. |
| Delivery domain | `operator/bridge_outbox.sqlite` | `0x51424F58` v1 (`outbox`, `ready`, `card_updates`, `summary_deliveries`, `publication_manifests`) | Single-DB transactional outbox; eliminates `ATTACH` readiness sidecars and merges operator/radar delivery tracking safely by namespace. |
| Private manual journal | `operator/manual_trade_journal.sqlite` | Restricted manual trade journal | Isolated from public evidence and Feishu callback readers. |
| Private Layer 2 account | `radar/account_context.sqlite` | Restricted Layer 2 read-only account context | Isolated Layer 2 access and schema; never merged with public Radar tables. |
| Radar Ops domain | `radar/radar_ops.sqlite` | `0x51524F50` v1 (`candidate_events`, `runtime_telemetry`, `recurrence`) | Unified Radar operational tables; preserves distinct claim/idempotency semantics. |
| Guardian ticks | `radar/guardian_ticks.sqlite` | Dedicated Guardian tick history | Retained separately to avoid schedule and table-name collisions with `radar_ops`. |
| Prospective scorecard | `radar/prospective_scorecard.sqlite` | Hypothetical vs actual reconciliation | Kept distinct from operational telemetry and private journals. |
| Workspace state domain | `workspace/workspace_state.sqlite` | `0x51575354` v1 (`client05_reviews_v3`, `feishu_gateway_nonces`, `feishu_ingress`, `guardian_incidents`, `opportunity_watchlist`) | Unified interactive workspace store with single-transaction `_watch_entry` atomicity and preserved `InaccessiblePaths` isolation (`-`-prefixed retired radar paths in ingress unit). |

## 2. Migration Tooling & Verification Evidence

- **Transactional Migrator:** `infrastructure/runtime-foundation/consolidate_runtime_data.py` supports `rehearsal`, `apply`, `verify`, and `rollback` with post-cutover delta guards and schema/app-ID/trigger validation.
- **Offline Regression:** End-to-end consolidation test suite `tests/phase02/test_v15_data_domain_consolidation.py` plus updated delivery/monitoring/ingress/watchlist tests passed offline (`1,406 passed, 2 skipped, 0 failed` per commit `f0e8e9e` record).
- **Direct Post-Cutover State Inspection (2026-12-11):** Active runtime symlink verified at `v1.3.0-runtime-f0e8e9e`; all 9 active domain SQLite files verified present alongside archived pre-cutover backup `archive/data-consolidation-20261211T111406Z/` (16 retired files). Sandbox, research, and sealed Holdout stores remain completely isolated.

## 3. Operational Boundaries

- A single all-purpose SQLite database is explicitly **not** the goal; authoritative evidence (`decision`, `market_evidence`), private data (`manual_trade_journal`, `account_context`), and research/Holdout remain physically isolated.
- Any future schema migration requires pinned source/target schema contracts, transactional rehearsal with exact parity verification, rollback custody, and explicit Owner authorization. No trade execution, private-data scope expansion, or Holdout access is implied.

## 4. INFRA-2.0 SQLite Concurrency & Domain Admission (`GATE_G0_OWNER_APPROVED`)

Per [INFRA20_CONTRACTS](../../../architecture/INFRA20_CONTRACTS.md) (`2026-12-12`), INFRA-2.0 preserves the deployed 9-domain baseline and adds strict single-writer isolation for the new `apps/quant_api` surface without collapsing trust boundaries:

- **Preserve `DELETE` Journal Mode (`B16`):** Existing domains and `trade_store.py` retain `PRAGMA journal_mode=DELETE` and `require_delete_journal` contracts (`quant_transport/sqlite_util.py`). No blanket WAL conversion is permitted across existing domains.
- **Zero Long-Lived SSE Locks:** `apps/quant_api` reads the 6 core operational/evidence/account domains (`decision`, `market_evidence`, `radar_ops`, `guardian_ticks`, `prospective_scorecard`, `account_context`) strictly via short `open_readonly_sqlite(..., query_only=ON)` snapshots and closes DB handles before streaming SSE frames. The bounded Phase I-1 exception adds read-only Workspace projections as specified in [the INFRA-2.0 contract](../../../architecture/INFRA20_CONTRACTS.md#phase-i-1-workspace-compatibility-amendment); it changes neither store ownership nor the deployed domain count.
- **Admitted Isolated INFRA-2.0 Domains:**
  - `terminal/terminal_app.sqlite` *(Phase I-1, app ID `0x51544150` v1)*: Exclusively owned by `apps/quant_api` for device token revocations, notification delivery receipts, AI sessions, extended trade memory, attribution snapshots, and kill-switch/allowlist metadata.
  - `execution/trade_execution.sqlite` *(Phase I-3, `DELETE` journal mode)*: Exclusively owned by `quant-execution-worker` for `TRADE-01`/`TRADE-02` intents, revisions, deadlines, claims, order legs, and reconciliation state; `apps/quant_api` holds read-only visibility only.
- **Source-Defined Auxiliary Stores Acknowledged:** Four additional stores present in source (`bridge_trade_execution.sqlite`, `trade_memory.sqlite`, `exchange_history.sqlite`, `account_snapshots.sqlite`) sit outside the deployed 9-domain production baseline and are activated only when their corresponding authorized feature paths require them.
