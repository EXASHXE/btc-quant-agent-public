# S9 Standalone Strategy Runtime Contract (Wave D2 P1)

**Status:** `STANDALONE_SYNTHETIC_P1` (Zero live wiring, zero CLI/runner/bridge/config edits; strictly precedes S5 production deployment and P2 integration)  
**Git Base Anchor:** `03af5397311641b042daef0b808047fed0fcc18e`  
**Design Authority:** `/root/workspace/project/quant-qrkp/r7/rev02/strategy_plugin_design_note.md` (`95d0e28d7133c3ed977f25f644e8fcd2ce7b1e50ac049ebea6a89808db17a0a8`)

---

## 1. Scope, Boundaries & Package Invariants

1. **Exact Write Set (9 New Files Only):**
   - `packages/quant_core/src/quant_core/strategy_contracts.py`
   - `packages/quant_core/src/quant_core/strategy_b2_adapter.py`
   - `packages/quant_core/src/quant_core/strategy_catalog.py`
   - `packages/quant_core/src/quant_core/strategy_selection.py`
   - `packages/quant_core/src/quant_core/strategy_journal_v2.py`
   - `packages/quant_core/src/quant_core/strategy_runtime.py`
   - `tests/phase02/test_s9_strategy_journal.py`
   - `tests/phase02/test_s9_strategy_runtime.py`
   - `docs/S9_STRATEGY_RUNTIME_CONTRACT.md`
2. **All Existing Files Frozen:** Zero edits to `model.py`, `engine_v1.py`, `strategy_v1.py`, `risk_v1.py`, `journal.py`, `reader.py`, `cli.py`, `collector.py`, `admission.py`, `rolling_cache.py`, `radar_snapshot.py`, `radar_runtime.py`, `quant_transport`, `quant_agent_bridge`, `quant_research`, `infrastructure/s6-radar`, packaging metadata, or existing tests.
3. **Four-Package DAG Preserved:**
   - `strategy_contracts.py` imports **Python 3.11+ stdlib only** (zero I/O, zero third-party packages).
   - Zero `quant_core -> quant_research` or `quant_core -> quant_agent_bridge` imports.
   - Zero dynamic imports (`importlib`, `__import__`, `eval`, `exec`), zero external plugin scripts, and zero third-party dependency additions.
4. **Live Isolation:** No live REST calls, no Feishu delivery, no production config edits, no cadence approval edits, no `RollingCache` retention changes, no real research candidate registration.

---

## 2. S9-A — Contracts, Identity & Closed Static Catalog

### 2.1 Immutable Contracts (`strategy_contracts.py`)
- **`DataRequirements` (`QUANT_STRATEGY_DATA_REQUIREMENTS_V1`):** Pins `symbols`, `raw_frames` (subset of `5m/15m/1h/4h/1d`), `derived_frames` (`1w` requires `1d` raw frame and `warmup_bars["1d"] >= 7 * warmup_bars["1w"]`), `warmup_bars`, `decision_cadence` (`5m/15m/1h/4h/1d/1w/EVERY_CYCLE`), `cadence_offset_ms`, `requires_funding`/`min_funding_points`, `requires_oi`/`requires_oi_unit_cert`/`min_oi_points`, and `requires_fast_context`.
- **`StrategySpec` (`QUANT_STRATEGY_SPEC_V1`):** Deep-frozen specification rejecting binary `float`, `NaN`, and `Infinity`. Computes deterministic SHA-256 digests:
  - `parameters_sha256` (canonical JSON over `parameters`),
  - `dependency_sha256` (canonical JSON over `dependency_digests`),
  - `spec_sha256` (canonical JSON over `schema_version`, `strategy_id`, `version`, `parameters`, `data_requirements`, `governance_ceiling`),
  - `code_sha256` (pinned exact SHA-256 over immutable implementation file bytes).
- **`StrategyIdentity` (`QUANT_STRATEGY_IDENTITY_V1`):** Combines `(strategy_id, strategy_version, spec_sha256, parameters_sha256, code_sha256, dependency_sha256, governance_ceiling, observation_mode)`. Enforces compile-time ceiling: `governance_ceiling == "SHADOW_ONLY"` with `observation_mode == "ELIGIBLE"` raises `STRATEGY_CEILING_VIOLATION`.
- **`StrategyProtocol`:** Runtime-checkable protocol (`spec`, `evaluate_cycle(eval_input) -> StrategyEvaluationOutput`).

### 2.2 Static Allowlist (`strategy_catalog.py`)
- **`DEFAULT_STRATEGY_CATALOG`** contains **only two entries**:
  1. `("B2_TREND_SETUP_V1", "1")` — `governance_ceiling = "ELIGIBLE_ALLOWED"`, `is_legacy_b2 = True` (**sole `ELIGIBLE_ALLOWED` entry**).
  2. `("SYNTHETIC_SHADOW_NOOP_V1", "1")` — `governance_ceiling = "SHADOW_ONLY"`, `is_synthetic_fixture = True`.
- Changing any rule parameter always creates a new immutable `(strategy_id, version, spec_sha256)` catalog entry; mutable parameter overrides in selection JSON are rejected with `MUTABLE_PARAMETERS_FORBIDDEN`.
- Test-local synthetic entries may only be attached via `StrategyCatalog.with_test_entries(...)` with `is_synthetic_fixture=True` and `strategy_id.startswith("SYNTHETIC_")`. Even when an offline test enables `allow_synthetic_eligible_for_offline_test=True` to test A->B switching, `StrategyRuntime` hard-rejects any non-`SYNTHETIC_QA_ONLY` evidence lane (`SYNTHETIC_ELIGIBLE_GENUINE_FORBIDDEN`) and never allows synthetic strategies to touch legacy `decision.sqlite`.
- Unknown ID (`UNKNOWN_STRATEGY_ID`), unknown version (`UNKNOWN_STRATEGY_VERSION`), spec/parameter/code/dependency hash mismatch, invalid mode, and governance ceiling violation all fail closed.

---

## 3. S9-B — Strict Selection, Atomic Approval Binding & Cycle-Boundary Reload

### 3.1 File & JSON Hardening (`strategy_selection.py`)
- Safe regular file reads use an `O_NOFOLLOW` ancestor directory walk from `/`, enforce owner UID, reject group/world-writable parent directories, reject symlinks/FIFOs/hardlinks (`st_nlink != 1`), reject group/world-writable or executable files, enforce bounded size (`<= 65,536` B for selection/approval), and verify TOCTOU invariants (`st_size`, `st_ctime_ns`, `st_nlink`).
- Strict JSON decoding rejects duplicate keys at any nesting depth (`DUPLICATE_JSON_KEY`), `NaN`/`Infinity` (`INVALID_JSON_CONSTANT`), binary `float` (`BINARY_FLOAT_FORBIDDEN`), and unknown/missing schema fields.

### 3.2 Schemas & Atomic Binding
- **`QUANT_STRATEGY_SELECTION_V1`:** Pins `selection_id`, `generation >= 1`, `conflict_policy` (`EXCLUSIVE_PER_SYMBOL` default), `eligible`, `drain[]`, `shadow[]`, and `previous_selection_sha256`. Rejects duplicate `(strategy_id, version)` across lanes and mutable parameter keys.
- **`QUANT_STRATEGY_APPROVAL_V1`:** Atomically binds `config_sha256`, `strategy_selection_sha256` (exact file bytes), `strategy_selection_canonical_sha256` (canonical selection digest), `release_manifest_sha256`, `feishu_config_sha256`, `approved_destination`, UTC validity window `[valid_from_utc, valid_until_utc)`, and `revoked == False`.
- **Absent vs. Explicit Selection Without Approval (`S9-F01`):**
  - When `selection_path` is absent (`not os.path.lexists`) and `approval_path is None`, `default_b2_selection` returns frozen `B2_TREND_SETUP_V1@1`.
  - When an explicit `selection_path` exists on disk and `approval_path is None`, operational validation **fails closed with `APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION`** (no hidden fallback to B2).
  - Unapproved explicit selection is isolated strictly behind an explicit opt-in flag `allow_unapproved_synthetic=False` (default `False`), and `StrategyRuntime` further rejects any unapproved non-default selection on non-`SYNTHETIC_QA_ONLY` evidence (`UNAPPROVED_SELECTION_GENUINE_FORBIDDEN`).
  - When `selection_path` exists and is malformed (broken symlink, bad permissions, bad JSON, hash mismatch, or ceiling violation), validation **always fails closed with zero hidden fallback to B2**.
- **Cycle-Boundary Snapshot, Immutable Cycle Identity & Drift Classification (`SelectionManager`, `S9-F03`, `E2-A01`):**
  - `atomic_publish_json` writes private `0o600` temp file -> `fsync` -> `os.replace` -> parent `fsync`.
  - `reload_at_cycle_boundary` validates the entire selection + approval bundle before updating `_active`. A rejected reload never activates and leaves `last_accepted_identity` intact and auditable alongside a `REJECTED` event in `audit_log`.
  - At cycle start, `build_cycle_boundary_identity` creates one immutable `CycleBoundaryIdentity` (`QUANT_S9_CYCLE_BOUNDARY_IDENTITY_V1`) binding `selection_canonical_sha256`, `selection_raw_sha256`, `approval_raw_sha256`, `bound_file_digests`, `generation_id`, `source_publication_sha256`, `cycle_ms`, `bar_cutoff_ms`, origin strategy identities, and canonical `planned_steps`. **No mutable on-disk reread ever replaces or activates a new selection mid-cycle.**
  - `inspect_mid_cycle_state` classifies on-disk state into 7 explicit categories before any commit and inside every drain/eligible SQLite `before_commit` hook:
    - `UNCHANGED` (`proceed=True`): byte-identical selection, approval, and bound files.
    - `NEXT_GENERATION_PENDING` (`proceed=True`): valid, approved (when required), strictly advancing generation (`generation > active.generation`) cryptographically chained via `previous_selection_sha256 == active.canonical_sha256`. Deferred strictly to the next cycle (`NEXT_GENERATION_DEFERRED_TO_NEXT_CYCLE`); the in-flight cycle completes cleanly under its immutable cycle-start `CycleBoundaryIdentity`.
    - `APPROVAL_REVOKED`, `APPROVAL_EXPIRED`, `UNAUTHORIZED_STORAGE_DRIFT`, `STORAGE_CORRUPTION`, `TRANSIENT_FAILURE` (`proceed=False`, `halt_required=True`): fail closed immediately with zero silent fallback to B2.
  - Existing per-symbol SQLite transaction guarantees remain unchanged; **cross-database atomicity is NOT claimed** (`cross_database_atomicity_claimed = False`).

---

## 4. S9-C — Legacy B2 Exact Adapter & Separate Versioned Journal V2

### 4.1 Legacy B2 Preservation (`strategy_b2_adapter.py`, `S9-F04`)
- `LegacyB2Adapter` delegates verbatim to frozen `Engine`, `Journal`, `CoreJournalReader`, and `cli.replay`.
- Zero rewrite of B2 cards, `card_id`, `episode_id`, risk math, event hashes, or `decision.sqlite` DDL (`B2_APP_ID = 0x51423244`, `user_version = 1`).
- Never migrates or modifies existing `decision.sqlite` schema.
- **Byte-Parity Semantics (`verify_b2_byte_parity`):**
  - `normalized_byte_parity` (`ignore_recorded_wall_ms=True`) compares exact canonical B2 card bytes excluding only wall-clock `journal_recorded_wall_ms`.
  - `raw_byte_parity` (`ignore_recorded_wall_ms=False`, verified under fixed-clock tests) proves 100% full raw byte parity including `journal_recorded_wall_ms`, SQLite `cards.payload` bytes, and `events` hash chain.

### 4.2 Separate Versioned Journal V2 (`strategy_journal_v2.py`)
- **Distinct Identity:** `JOURNAL_V2_APP_ID = 0x51533932` (`"QS92"`), `JOURNAL_V2_USER_VERSION = 2`, `QUANT_DECISION_JOURNAL_V2`, `QUANT_STRATEGY_CARD_V2`, `QUANT_STRATEGY_EPISODE_V2`.
- **Private Path & Zero Operator Alias:** Rejects operator filenames (`decision.sqlite`, `market_evidence.sqlite`, `bridge_outbox.sqlite`, `recurrence.sqlite`), rejects any directory containing operator markers, rejects protected live directories (`.quant-v080`, `.quant-v080-venv`, `.hermes`, `.quant-research-data`), and enforces `0o700` private directories and `0o600` regular files (`O_NOFOLLOW`).
- **Collision-Free Multi-Strategy Layout:**
  - Shadow lane: `<shadow_root>/shadow/<strategy_id>__v<ver>__<spec8>.sqlite`
  - V2 eligible lane (offline synthetic / future V2): `<shadow_root>/journals/<strategy_id>__v<ver>__<spec8>.sqlite`
  - Uniqueness constraint: `UNIQUE(strategy_id, strategy_version, spec_sha256, symbol, as_of)`.
- **Append-Only & Atomic Crash Safety:** `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `PRAGMA synchronous=FULL`, `PRAGMA journal_mode=DELETE`, `BEGIN IMMEDIATE`, append-only authorizer, and 8 `BEFORE UPDATE/DELETE` triggers (`S9_V2_APPEND_ONLY`) across `identity`, `episodes`, `cards`, `events`.
- **Fail-Closed Rejections:** Incompatible duplicate at same `(strategy, version, spec, symbol, as_of)`, backdated evaluation, future evidence (`bar_cutoff_ms > as_of_ms` or future bar/episode timestamps), wrong mode for lane, `DRAIN_ONLY` creating a new episode, illegal episode transitions, episode immutability conflict, DDL/trigger/hash-chain corruption.
- **Deterministic Replay (`replay_journal_v2`):** Verifies the V2 journal via read-only `StrategyJournalV2Reader`, resolves exact `(strategy_id, version, spec_sha256, code_sha256)` via `catalog.resolve_for_replay(...)` (raising `REPLAY_VERSION_UNAVAILABLE` if missing/drifted), and re-executes history into in-memory `ReplayJournalV2` (raising `REPLAY_MISMATCH` on any divergence). Old `CoreJournalReader` stays completely unchanged.

---

## 5. S9-D — Shared Immutable Input, Clocks, Switch/Drain/Rollback & Shadow Isolation

### 5.1 Shared Immutable Input Generation (`strategy_runtime.py`, `S9-F02`)
- `SharedInputProvider.acquire(cycle_ms, symbols)` executes **exactly once per cycle** (`acquisition_calls == 1`) to build one causally-filtered, frozen `SharedMarketGeneration` shared read-only by all consumers (including frozen B2 via `SharedGenerationSnapshotAdapter(MarketSnapshotAdapter)` with zero separate `MarketSnapshotAdapter` opened by `StrategyRuntime`, and zero edits to frozen B2).
- `CausalAdapterInputProvider` reads each symbol once per cycle from `CausalAdapter` (or an injected `MarketSnapshotAdapter`), populating both `SymbolMarketSnapshot` bars/funding/OI/context for V2/shadow strategies and `legacy_market` for B2 via `SharedGenerationSnapshotAdapter`.
- `network_savings_claimed` is pinned to `False` (in-memory cycle deduplication only; additional frames, symbols, or deeper retention still carry real transport costs).
- `RollingCacheInputProvider` opens existing validated `RollingCache` with `create=False` and reads via `cache.snapshot()` without mutating cache files or changing `RETENTION_OPENS`.
- **Causal Stripping & Independent Clocks:** Any bar with `close_ms > bar_cutoff_ms` or `available_ms > cycle_ms` (and any funding/OI point with `event_ms > cycle_ms` or `available_ms > cycle_ms`) is stripped before generation hashing, guaranteeing zero lookahead and exact invariance under future-data perturbation.
- **Causal Closed-Week `1w` Derivation (`derive_closed_weekly_bars`):** Emits a `DerivedBar(frame="1w")` only when `week_close_ms <= bar_cutoff_ms` and all 7 consecutive ISO-UTC daily bars (Mon 00:00Z through Sun 24:00Z) are present with zero gaps. Never fabricates partial/forming/fictitious weeks; fails closed (`WEEKLY_INCOMPLETE_OR_INSUFFICIENT`) when insufficient (including against standard 45-day `RollingCache`).
- **Fail-Closed Data Gates:** Missing symbol, missing raw frame, bar gap/duplicate (`FRAME_DATA_GAP`), warmup shortfall (`WARMUP_INSUFFICIENT`), missing funding (`FUNDING_MISSING_OR_INSUFFICIENT`), missing OI (`OI_MISSING_OR_INSUFFICIENT`), uncertified OI unit (`OI_UNIT_CERT_MISSING`), and missing fast context (`FAST_CONTEXT_MISSING`) fail closed cleanly.

### 5.2 Switch (`A -> B`), `DRAIN_ONLY`, `EXCLUSIVE_PER_SYMBOL` & Rollback
- **Cycle-Boundary Switch:** Old strategy A moves to `drain[]` (`observation_mode="DRAIN_ONLY"`) preserving its exact originating `(strategy_id, version, spec_sha256, code_sha256)` while B becomes `eligible`.
- **Drain Invariants:** A opens **zero new episodes** and evaluates only symbols with an active non-terminal episode (`CANDIDATE/TRIGGERED/EXECUTABLE`) until terminal `INVALID` or `EXPIRED`.
- **Conflict Policy (`EXCLUSIVE_PER_SYMBOL`):** While A holds an active eligible episode on symbol `S` (including the cycle in which A publishes its terminal `INVALID`/`EXPIRED` transition), B is deferred on `S` (`DEFERRED_BY_DRAINING_EPISODE`) to prevent same-cycle eligible contention, while B evaluates non-conflicting symbols immediately. On the following cycle after A reaches terminal state, A reports `DRAINED_NO_ACTIVE_EPISODE` and B assumes `S`.
- **Signal Episode != Exchange Position:** Every V2 card and cycle receipt carries `episode_domain = "SIGNAL_EPISODE_ONLY"`, `exchange_position_managed = False`, and `account_context_status = "UNAVAILABLE"`. Transitioning an episode to `DRAIN_ONLY`, `INVALID`, or `EXPIRED` never closes or tracks any live manual exchange position.
- **Rollback (`B -> A`):** Atomically restores the prior selection + approval binding at the next cycle boundary (`O(1)`), with **zero SQLite schema downgrade or migration**; both strategies' append-only journals remain intact and replayable.

### 5.3 Strict Shadow Fault & Data Isolation
- Shadow execution runs inside an airtight per-strategy, per-symbol exception boundary after eligible execution.
- Any exception raised by a shadow strategy records a bounded `SHADOW_EVAL_ERROR` card in that shadow strategy's isolated V2 journal (without altering any rolled-back DB state on commit crash) and **never blocks, aborts, or alters B2/eligible execution**.
- Synthetic shadow cards never enter legacy `decision.sqlite`, `CycleResult.production_card_ids`, `quant_agent_bridge` / Feishu outbox, or account overlays.

---

## 6. Wave E2 — Durable V2 Cycle Receipts, Partial-Halt Semantics & Restart Reconciliation (`E2-A01`, `E2-A02`, `E2-A03`)

### 6.1 Separate Append-Only V2 Cycle Receipt Store (`strategy_journal_v2.py`)
- **Zero Legacy/V2 DDL Changes:** Durable cycle completion and partial-halt state lives in a separate private append-only SQLite database at `<shadow_root>/runtime/cycle_receipts_v2.sqlite` (`CYCLE_RECEIPT_V2_APP_ID = 0x51533943` / `"QS9C"`, `user_version = 2`, `QUANT_CYCLE_RECEIPT_V2`). Frozen legacy `decision.sqlite` (`B2_APP_ID = 0x51423244`) and per-strategy `StrategyJournalV2` (`JOURNAL_V2_APP_ID = 0x51533932`) schemas are unchanged.
- **Append-Only Integrity:** Protected by `PRAGMA synchronous=FULL`, `PRAGMA journal_mode=DELETE`, `BEGIN IMMEDIATE`, append-only SQLite authorizer, `BEFORE UPDATE/DELETE` triggers (`S9_CYCLE_RECEIPT_APPEND_ONLY`), and hash-chained `cycle_receipt_events` verified by independent read-only `CycleReceiptReaderV2`.
- **Receipt Persistence Fail-Closed:** If creating or appending a required receipt fails (`CYCLE_RECEIPT_PERSISTENCE_FAILED`), the runtime fails closed instead of silently reporting success.

### 6.2 Committed vs. Uncommitted Step Contract & `CYCLE_PARTIAL_HALTED` (`strategy_runtime.py`)
- **Zero Commits Before Failure (`CYCLE_ABORTED_PRE_COMMIT`):** If unsafe mid-cycle drift/revocation/expiry/corruption/transient failure occurs before any journal write has committed, the current transaction rolls back with zero committed cards, `CYCLE_ABORTED_PRE_COMMIT` is recorded, and `SelectionError` (or the originating fail-closed error) is raised.
- **Failure After Partial Commit (`CYCLE_PARTIAL_HALTED`):** If unsafe drift/revocation/expiry/corruption/transient failure occurs after one or more symbols have already committed (e.g., after `BTCUSDT` commits and before `ETHUSDT` or `SOLUSDT` commits):
  - Already-committed journal rows are **preserved intact** (zero destructive edits or rollbacks on append-only journals).
  - The failing uncommitted symbol rolls back cleanly; remaining pending symbols and shadow execution halt immediately.
  - A durable `CYCLE_PARTIAL_HALTED` receipt is appended with exact `completed_steps`, `pending_steps`, `origin_strategy_identity`, `source_generation_id`, `source_publication_sha256`, `halt_classification`, and `halt_error_code`.
  - Complete-success publication is explicitly suppressed: `publication_suppressed = True`, `logical_publication_id = None`, `production_card_ids = ()`, while `committed_card_ids` retains the deduplicated audit list of already-committed rows.
  - Advancing `run_cycle()` to a later `cycle_ms` is blocked (`UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION`) until the unresolved cycle is explicitly reconciled.

### 6.3 Restart Reconciliation, Idempotency & Deduplication Scope
- **`StrategyRuntime.reconcile_cycle(...)`:**
  - Verifies the persisted `CycleBoundaryIdentity` and retained catalog code/spec (`catalog.resolve_for_replay`).
  - Scans durable legacy (`CoreJournalReader`) and V2 (`StrategyJournalV2Reader`) journals read-only to detect cards committed before a crash between legacy/V2 commit and V2 receipt write, and verifies every receipted `card_id` still exists on disk.
  - **Deterministic Recovery (`CYCLE_RECOVERED_COMPLETED`):** When on-disk selection/approval guard is safe (`UNCHANGED` or `NEXT_GENERATION_PENDING`) and the exact original `SharedMarketGeneration` matches `boundary` (`generation_id`, `cycle_ms`, `bar_cutoff_ms`, `source_publication_sha256`, `evidence_lane`, `source_origin`), skips already-committed steps (preserving `EXCLUSIVE_PER_SYMBOL` and `DRAIN_ONLY` no-new-episode), executes only pending steps, and produces the exact same deterministic `logical_publication_id` and deduplicated `production_card_ids` as an uninterrupted cycle.
  - **Explicit Safe Halt (`CYCLE_RECOVERY_HALTED`):** If reconstruction is impossible or unsafe (`RECOVERY_ORIGINAL_GENERATION_UNAVAILABLE`, `RECOVERY_GENERATION_DIGEST_MISMATCH`, `RECOVERY_AMBIGUOUS_COMMIT_CONFLICT`, `RECOVERY_COMMITTED_ROW_MISSING`, `RECOVERY_JOURNAL_INTEGRITY_ERROR`, `RECOVERY_STRATEGY_VERSION_UNAVAILABLE`, or unsafe mid-cycle guard such as `APPROVAL_REVOKED`/`APPROVAL_EXPIRED`/`STORAGE_CORRUPTION`), appends `CYCLE_RECOVERY_HALTED` with `publication_suppressed = True` and `logical_publication_id = None`, preserving all prior committed rows untouched.
  - **Idempotency & Scope Boundary:** Repeated `reconcile_cycle` or duplicate `run_cycle` on a completed cycle performs zero writes and returns the exact same `logical_publication_id` and `cycle_receipt_id`. `dedup_scope` is pinned to `IN_PROCESS_LOGICAL_CANDIDATE_ID_ONLY_NO_EXTERNAL_DELIVERY` (`external_delivery_wired = False`, `cross_database_atomicity_claimed = False`), explicitly distinguishing in-process logical candidate ID deduplication from external Feishu/bridge delivery (not wired in standalone P1/E2).

---

## 7. Wave F4 — Final Publication Approval Guard & Exact Recovery Identity Binding (`P2 Offline Hardening`)

### 7.1 Final Publication Approval Guard (`strategy_selection.py`, `strategy_journal_v2.py`, `strategy_runtime.py`)
- **Explicit Fail-Closed Gate Before Publication/Visibility (`SelectionManager.verify_final_publication_approval`):**
  - Executed **immediately before** and **inside the SQLite `before_commit` transaction hook** of every eligible publication receipt (`CYCLE_COMPLETED` in `run_cycle` and `CYCLE_RECOVERED_COMPLETED` in `reconcile_cycle`), as well as before re-exposing completed `production_card_ids` on duplicate `run_cycle`, repeated `reconcile_cycle`, or explicit `StrategyRuntime.verify_cycle_publishable(cycle_id, now_utc=...)`.
  - Rejects unapproved explicit selections (`APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION`, `FINAL_PUBLICATION_APPROVAL_MISSING`), unapproved non-`SYNTHETIC_QA_ONLY` runs (`UNAPPROVED_SELECTION_GENUINE_FORBIDDEN`), revoked approvals (`APPROVAL_REVOKED`), expired approvals (`APPROVAL_EXPIRED`), unauthorized storage drift (`UNAUTHORIZED_STORAGE_DRIFT`), storage corruption (`STORAGE_CORRUPTION`), and transient I/O failures (`TRANSIENT_FAILURE`).
  - `CycleReceiptStoreV2` and `CycleReceiptReaderV2` independently enforce that every `CYCLE_COMPLETED` and `CYCLE_RECOVERED_COMPLETED` row carries a verified `final_publication_approval.approved == True` record (`CYCLE_RECEIPT_FINAL_APPROVAL_REQUIRED`).
- **`CYCLE_PUBLICATION_BLOCKED` Semantics (Zero Leaked Output, Zero Distributed Transactions):**
  - If final approval fails after symbols have committed (for example, approval is revoked or expires after the final symbol commits and before `CYCLE_COMPLETED` or `CYCLE_RECOVERED_COMPLETED` commits), the publication receipt transaction rolls back cleanly with zero `CYCLE_COMPLETED`/`CYCLE_RECOVERED_COMPLETED` row persisted.
  - A durable `CYCLE_PUBLICATION_BLOCKED` receipt is appended preserving all already-committed journal rows untouched (`committed_card_ids`), with `publication_suppressed = True`, `logical_publication_id = None`, `production_card_ids = ()`, and `final_publication_approved = False`.
  - Advancing `run_cycle()` to a later `cycle_ms` remains blocked (`UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION`) until valid approval is restored and reconciled cleanly.

### 7.2 Exact Recovery Identity Binding (`QUANT_S9_RECOVERY_IDENTITY_V1`)
- **Immutable Cryptographic Binding (`RecoveryIdentity`):**
  - Every `CycleReceiptStoreV2` event (including `CYCLE_PARTIAL_HALTED`, `CYCLE_PUBLICATION_BLOCKED`, `CYCLE_RECOVERY_HALTED`, `CYCLE_COMPLETED`, and `CYCLE_RECOVERED_COMPLETED`) persists an immutable `RecoveryIdentity` and indexed `recovery_identity_id` (included in the append-only hash chain `_receipt_envelope_sha`) binding:
    - `cycle_id` and `boundary_digest`,
    - `generation_digest` (`generation_id`) and `source_publication_sha256`,
    - `selection_digest` (`selection_canonical_sha256`) and `selection_raw_sha256`,
    - `approval_digest` (`approval_raw_sha256`) and `bound_file_digests_sha256`,
    - `committed_symbol_set` and `committed_symbol_set_digest` (canonical SHA-256 over sorted committed step `(lane, strategy_id, strategy_version, spec_sha256, code_sha256, symbol, card_id)` tuples),
    - `pending_symbol_set` and `pending_steps_digest`.
- **Fail-Closed Verification on Read & Reconciliation:**
  - `CycleReceiptReaderV2` independently recomputes `RecoveryIdentity` from each row's `boundary_identity`, `completed_steps`, and `pending_steps`, rejecting any tampered partial-cycle record (`CYCLE_RECEIPT_RECOVERY_IDENTITY_TAMPERED`).
  - `StrategyRuntime.reconcile_cycle(...)` verifies that on-disk committed rows match the partial-halt receipt's `committed_symbol_set_digest` (`RECOVERY_COMMITTED_SET_DRIFT_VS_RECEIPT`) and fails closed on any caller-presented mismatch in `expected_recovery_identity`, `expected_recovery_identity_id`, `expected_selection_digest`, or `expected_approval_digest` (`RECOVERY_IDENTITY_CYCLE_MISMATCH`, `RECOVERY_IDENTITY_GENERATION_MISMATCH`, `RECOVERY_IDENTITY_SELECTION_MISMATCH`, `RECOVERY_IDENTITY_APPROVAL_MISMATCH`, `RECOVERY_IDENTITY_COMMITTED_SET_MISMATCH`, `RECOVERY_IDENTITY_DIGEST_MISMATCH`, `RECOVERY_IDENTITY_MISMATCH`), emitting `CYCLE_RECOVERY_HALTED` with zero new journal writes and suppressed publication.
  - On exact matching `RecoveryIdentity` (including repeated idempotent retries referencing `resumed_from_recovery_identity`), reconciliation completes deterministically with identical `logical_publication_id` and `cycle_receipt_id` and zero duplicate journal or publication rows.

### 7.3 Exact Legacy B2 Recovery Identity & Ambiguity Fail-Closed Contract (`E2-F02` Closeout)
- **Frozen Legacy Producer Semantics (No Schema/Card Rewrite):**
  - Frozen legacy `Engine.evaluate()` (`engine_v1.py`) derives `card_id = digest([symbol, market.evaluated_ms, market.source, source_error, reprice_minutes, episode_id])`, writes `as_of = market.evaluated_ms` (publication `visible_ms`, which is strictly `<= boundary.cycle_ms` and typically `< boundary.cycle_ms`), stores neither `cycle_id` nor `cycle_ms` in `decision.sqlite`, and returns cached rows on repeated identical `(symbol, evaluated_ms, receipt)` inputs.
  - Consequently, heuristic discovery using only `source_publication_sha256`, `evaluated_ms <= boundary.cycle_ms`, or uniqueness is **strictly forbidden** because a unique prior-cycle card sharing the same publication cannot be distinguished from a current-cycle commit on disk alone.
- **Hash-Chained Pre-Cycle Legacy Baseline (`S9_LEGACY_RECOVERY_BASELINE_V1`):**
  - Before writing `CYCLE_STARTED` and before committing any legacy B2 step, `StrategyRuntime.run_cycle()` captures an immutable, O(1)-bounded per-step snapshot of `decision.sqlite` (`pre_existing_card_count`, `pre_existing_cards_digest`, `pre_existing_latest_card_id`, `pre_existing_latest_as_of`, `pre_existing_expected_card_present`, `pre_existing_same_pub_card_ids`) plus exact deterministic producer bindings (`expected_card_id`, `expected_evaluated_ms`, `expected_receipt_sha256`, `expected_source_scan_id`, `expected_source_lineage`) inside `CYCLE_STARTED`'s hash-chained `reconciliation_detail["legacy_recovery_baseline"]`.
- **Reconciliation Verification Rules (`StrategyRuntime.reconcile_cycle`):**
  - **Prior-Step Receipt Present (`STEP_COMMITTED` / `CYCLE_PARTIAL_HALTED`):** Verified directly by exact durable `card_id` lookup in `decision.sqlite` (`_verify_legacy_b2_prior_receipt_card`), checking `symbol`, `source_publication_sha256`, `bar_cutoff_venue_ms`, `source_origin`, `source_lane`, `evaluated_ms <= boundary.cycle_ms`, and baseline `(expected_card_id, expected_evaluated_ms, expected_receipt_sha256)` (`RECOVERY_COMMITTED_ROW_MISSING` or `RECOVERY_PRIOR_RECEIPT_CARD_MISMATCH` on any mismatch).
  - **No Prior-Step Receipt (`_discover_legacy_b2_card`):**
    - **No Commit (Cleanly Pending):** Proved only when `decision.sqlite` matches the pre-cycle prefix (`len(new_cards) == 0`), zero pre-existing cards share `source_publication_sha256` or `expected_card_id`, and no pre-existing card conflicts at/after `expected_evaluated_ms` or `boundary.cycle_ms`.
    - **Crash After Commit Before `STEP_COMMITTED` (Exact Proof Only):** Proved only when `CYCLE_STARTED` contains a verified `S9_LEGACY_RECOVERY_BASELINE_V1`, zero pre-existing cards shared `source_publication_sha256` or `expected_card_id`, `len(new_cards) == 1`, prefix digest matches `pre_existing_cards_digest`, the single newly-appended card is not claimed by any other cycle in `cycle_receipts_v2.sqlite`, and its `(card_id, evaluated_ms, evaluation_receipt digest, source_publication_sha256, bar_cutoff_venue_ms, source_origin, source_lane)` match the exact cycle baseline.
    - **Explicit Safe Ambiguity Halt (`CYCLE_RECOVERY_HALTED`):** Any prior-cycle or standalone pre-existing card sharing `source_publication_sha256` / `expected_card_id` without a current-cycle step receipt (`RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS`), any unbaselined unreceipted card (`RECOVERY_LEGACY_UNPROVEN_CARD_AMBIGUOUS`), multiple ambiguous cards or mismatched publication/timestamp/card (`RECOVERY_AMBIGUOUS_COMMIT_CONFLICT`), or journal prefix shrinkage/tampering (`RECOVERY_JOURNAL_INTEGRITY_ERROR`) fails closed with `CYCLE_RECOVERY_HALTED`, `publication_suppressed = True`, `logical_publication_id = None`, `production_card_ids = ()`, and zero rerun/duplicate legacy writes.
