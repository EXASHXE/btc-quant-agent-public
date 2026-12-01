# S9 Publication & Product Integration Contract (Wave G / G1)

**Status:** `G1_PRODUCT_INTEGRATION_WIRED` (Local offline integration complete; awaiting independent Sol WEB QA acceptance and separate G3 release rotation)
**Base Commit (CLIENT-01 + Bridge Prep Seam):** `6f2d2ed89aa2d88075b6afbbfad5f0a2d5cf73dc` (ancestor CLIENT-01 `5ea6b318a42bc9fcfe6ed2a77b615eebc32b63b7`)
**Accepted S9 Source Commit (Stage 1 Exact Import):** `1ad3d9a189863037a8036c7d2a35ac9999ac8594` (common ancestor `03af5397311641b042daef0b808047fed0fcc18e`)
**Task ID:** `TASK-WAVEG-G1-PRODUCT-INTEGRATION-20261129`

---

## 1. Scope, Two-Stage Write Set, and Explicit Non-Claims

This contract governs the unified product integration of accepted S9 (`StrategyRuntime`, `SelectionManager`, `CycleReceiptStoreV2`) with the accepted CLIENT-01 / B2 bridge and radar stack under explicit opt-in, while preserving byte-identical frozen B2 core/DDL, `outbox.py`, CLIENT-01 renderers, and default B2 behavior when S9 is not enabled.

### 1.1 Exact Two-Stage Write Set
1. **Commit 1 (Stage 1 — Exact 9-file byte-for-byte S9 import from `1ad3d9a189863037a8036c7d2a35ac9999ac8594`):**
   - `packages/quant_core/src/quant_core/strategy_b2_adapter.py`
   - `packages/quant_core/src/quant_core/strategy_catalog.py`
   - `packages/quant_core/src/quant_core/strategy_contracts.py`
   - `packages/quant_core/src/quant_core/strategy_journal_v2.py`
   - `packages/quant_core/src/quant_core/strategy_runtime.py`
   - `packages/quant_core/src/quant_core/strategy_selection.py`
   - `tests/phase02/test_s9_strategy_journal.py`
   - `tests/phase02/test_s9_strategy_runtime.py`
   - `docs/S9_STRATEGY_RUNTIME_CONTRACT.md`
2. **Commit 2 (Stage 2 — Narrow integration strictly within 10 authorized paths):**
   - `packages/quant_core/src/quant_core/cli.py` (minimal writer-lock wrapper ONLY; old/new SHA-256 recorded for G3 rotation; zero signal/calculation/replay/version-pin changes)
   - `packages/quant_core/src/quant_core/strategy_runtime.py` (canonical writer locking + read-only verification constructor + read-only latest publishable cycle resolver)
   - `packages/quant_agent_bridge/src/quant_agent_bridge/s9_publication.py` (`TrustedS9ReadOnlyVerifier`, `S9ReadOnlyVerifierConfig`, `build_readonly_s9_gate`, `verify_delivery_target`, `resolve_current_cycle_id`)
   - `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_sender.py` (explicit opt-in S9 4-checkpoint delivery gate + post-claim/pre-POST recheck + Card B `send_analysis` S9 gating)
   - `packages/quant_agent_bridge/src/quant_agent_bridge/facade.py` (writer lock on `record_manual_feedback` + S9-gated product visibility vs explicit immutable historical audit)
   - `packages/quant_agent_bridge/src/quant_agent_bridge/cli.py` (explicit `--s9-*` opt-in flags reconstructing local read-only verifier inside `quant-bridge` + `--audit-history`)
   - `infrastructure/s6-radar/run_radar.py` (`S9BridgeBinding`, `deliver_s9_cycle_cards`, optional `s9_binding` on `_deliver_alerts`)
   - `tests/phase02/test_s9_integration_publish_gate.py` (preserved synthetic seam regression suite)
   - `tests/phase02/test_s9_product_integration.py` (real `StrategyRuntime` + real `verify_cycle_publishable` + loopback HTTPS + subprocess INT-01..INT-07 integration suite)
   - `docs/S9_PUBLICATION_INTEGRATION_CONTRACT.md` (this contract)

### 1.2 Permanently Frozen / Untouched Modules
- Frozen B2 core & DDL: `model.py`, `engine_v1.py`, `strategy_v1.py`, `risk_v1.py`, `journal.py`, `reader.py`
- Frozen bridge outbox & schema: `outbox.py` (`DeliveryKey`, `Outbox`, `bridge_outbox.sqlite` DDL)
- Imported selection contract: `strategy_selection.py` (byte-identical to Commit 1)
- Frozen CLIENT-01 renderers: `feishu_card.py`, `analysis_card.py`
- Transport, research, Hermes assets, proactive AI (`run_analysis.py` remains disabled), version pins, and dependencies.

### 1.3 Explicit Non-Claims & Residual Risks
- **No cross-database atomicity (`cross_database_atomicity_claimed = False`):** `decision.sqlite`, `cycle_receipts_v2.sqlite`, and `bridge_outbox.sqlite` remain separate SQLite databases with no distributed 2PC transaction.
- **Residual check-to-send race:** Even after the 4th fresh check immediately following `outbox.claim(key)` and immediately before `post_json(..., MESSAGES_PATH, ...)`, a sub-millisecond Owner revocation or approval expiry between the return of Checkpoint 4 and packet transmission on the TLS socket cannot be prevented without a remote atomic lock at the provider. This residual window is bounded and documented; once `outbox.claim(key)` has committed `'ATTEMPTED'`, any post-claim failure records terminal `FAILED` (or leaves `'ATTEMPTED'` -> `UNKNOWN_DELIVERY` on finish error) with **zero message POST** and **no automatic retry**.
- **Operational writer exclusivity (not OS-level mandatory SQLite confinement):** Supported legitimate writers serialize via the canonical advisory `flock` lock file `<state>/.operator.lock` (`scan_lock`). Arbitrary out-of-band processes opening `decision.sqlite` directly with `sqlite3` are **not** forcibly blocked by OS kernel confinement; if an out-of-band writer mutates `decision.sqlite`, S9's `S9_LEGACY_RECOVERY_BASELINE_V1` detects the unexpected mutation and fails closed with `CYCLE_RECOVERY_HALTED` (`publication_suppressed=True`).

---

## 2. INT-01: Process-Boundary Writer Exclusivity & Crash Recovery

### 2.1 Canonical Lock (`quant_core.cli.scan_lock`)
- Every supported legitimate writer to `decision.sqlite` acquires `quant_core.cli.scan_lock(state)` (`<state>/.operator.lock`, exclusive non-blocking `fcntl.flock(LOCK_EX | LOCK_NB)`, failing closed immediately with `SourceBlocked("ACTIVE_SCAN_LOCKED")`).
- `scan_lock` enforces `secure_dir_stat` on the parent directory plus regular-file, `st_uid == geteuid()`, `st_nlink == 1`, and `0o600` permission checks (`SourceBlocked("OPERATOR_LOCK_PERMISSIONS")`).
- `scan_lock` remains **non-reentrant** (preserving `test_s5_cadence.py` single-thread contention semantics). Internal callers avoid nested lock deadlock via `_evaluate_unlocked`:
  - `quant_core.cli.evaluate(state, ...)` acquires `scan_lock(state)` and delegates to `_evaluate_unlocked`.
  - `quant_core.cli.scan` (offline + live) and `quant decide` acquire `scan_lock(state)` once and call `_evaluate_unlocked`.
  - `quant reset-stop` acquires `scan_lock(state)` around ledger/state mutations.
  - `AgentFacade.record_manual_feedback(...)` (`quant-bridge feedback`) acquires `scan_lock(self.state)` around `Journal.manual(...)`.
  - `StrategyRuntime.run_cycle(...)` and `StrategyRuntime.reconcile_cycle(...)` acquire canonical `scan_lock` on `legacy_state_dir` and `shadow_root` in deterministic `(st_dev, st_ino)` order (preventing AB/BA deadlock if paths alias or overlap), mapping lock contention to `RuntimeExecutionError("ACTIVE_SCAN_LOCKED", ...)`.
- `quant replay`, `quant cards`, `quant inspect`, and read-only `quant-bridge query`/`render` are strictly read-only and do NOT write `decision.sqlite` or create `.operator.lock`.

### 2.2 Crash Recovery & Partial Cycle Halt
- Because `flock` is bound to open file descriptions, an abrupt process crash releases the lock automatically on kernel fd close without stale lock files blocking restart.
- If an S9 cycle halted mid-commit (`CYCLE_PARTIAL_HALTED`, `CYCLE_PUBLICATION_BLOCKED`, or `CYCLE_RECOVERY_HALTED`), `StrategyRuntime.run_cycle` refuses to advance to any new `cycle_ms` (`UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION`) until `reconcile_cycle` resolves it, and `resolve_latest_publishable_cycle_id()` fails closed with `CYCLE_NOT_PUBLISHABLE`.

---

## 3. INT-02: Dual-Identity Dedup Contract & Proposal Resolution

### 3.1 Resolution of S9 `logical_publication_id` vs `DeliveryKey` Proposal Discrepancy
Early S9 notes discussed binding external delivery to `logical_publication_id`. That proposal is **explicitly rejected as a replacement for `DeliveryKey`** for two safety reasons:
1. **Cross-cycle resend prevention:** A recovered cycle (`CYCLE_RECOVERED_COMPLETED`) or a subsequent cycle referencing an unchanged historical card produces a different `(cycle_id, logical_publication_id)`. Replacing `DeliveryKey` with `logical_publication_id` would bypass idempotency and resend already-delivered cards.
2. **Multi-card uniqueness within one cycle:** One S9 cycle publishes up to 3 symbol cards (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) sharing a single `logical_publication_id`. Replacing `DeliveryKey` with `logical_publication_id` would collapse distinct cards onto one key and one `provider_uuid`.

### 3.2 Mandatory Dual-Identity Architecture (`S9DualDeliveryIdentity`)
`outbox.py` (`DeliveryKey`, `Outbox`, `APP_ID = 0x51424F58`, `user_version = 1`, `UNIQUE(card_id, receive_id, card_digest, state)`) remains **byte-identical and permanently frozen**:
- **Layer A — Logical Cycle Publishability Scope (S9):** `(cycle_id, cycle_receipt_id, logical_publication_id, recovery_identity_id)` independently binds the cycle receipt, eligible `production_card_ids`, and live Owner approval.
- **Layer B — Physical At-Most-Once Card Delivery (Frozen Outbox):** Unchanged `DeliveryKey(card_id, receive_id, card_digest)` and `provider_uuid() = "qv080-" + digest(["V080_QUANT_AGENT_CONTRACT_V1", "FEISHU", card_id, receive_id, card_digest])[:36]`.
- **Invariant:** A repeated historical card appearing in a later approved S9 cycle computes the exact same `DeliveryKey` and `provider_uuid()`, hits `Outbox.prior_result(key)`, and returns `ALREADY_SENT` with **zero** second HTTP POST.

---

## 4. INT-03: Trusted Read-Only Verifier Across Radar -> `quant-bridge` Boundary

### 4.1 No Caller-Supplied Approval or Serialized Envelope
- Across the `infrastructure/s6-radar/run_radar.py` -> `quant-bridge` subprocess boundary, callers pass **only** canonical local filesystem paths (`--s9-shadow-root`, `--s9-selection-path`, `--s9-approval-path`, `--s9-config-path`, `--s9-release-manifest-path`, `--s9-feishu-config-path`) plus `--s9-cycle-id`.
- `quant-bridge` **never** accepts serialized approval JSON, cached `S9PublicationIntent` objects, or caller-supplied decision envelopes over CLI flags, env vars, or stdin.
- CLI `--expected-receive-id` is treated solely as an additional cross-check against `feishu.json`; authoritative destination and `feishu_config_sha256` verification always reads the Owner-protected `approval_path` directly via `TrustedS9ReadOnlyVerifier.verify_delivery_target`.

### 4.2 Strictly Read-Only Local Reconstruction (`TrustedS9ReadOnlyVerifier`)
- `S9ReadOnlyVerifierConfig.validate()` walks every path from `/` using `O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC`, rejecting relative paths, `..`, symlinks (leaf or any ancestor), hardlinks (`st_nlink != 1`), wrong UID, group/world writable dirs, non-`0o600` owner-only files, and forbidden protected components on `shadow_root`.
- `TrustedS9ReadOnlyVerifier` instantiates `SelectionManager(..., allow_unapproved_synthetic=False)` and `StrategyRuntime.for_readonly_verification(...)` (using `_ReadOnlyVerificationInputProvider` with `readonly_verifier=True`).
- Calling `run_cycle` or `reconcile_cycle` on a read-only verifier instance fails closed immediately (`READONLY_VERIFIER_WRITE_FORBIDDEN`).
- Verification opens `CycleReceiptReaderV2` in SQLite read-only mode (`?mode=ro`, `PRAGMA query_only=ON`) and reads JSON artifacts via `read_safe_regular_bytes`, creating **zero** databases, **zero** lock files, and **zero** filesystem mutations.
- All S9 CLI flags are **explicit opt-in**: omitting `--s9-*` leaves default B2 CLI behavior completely unchanged; partial `--s9-*` flags fail closed with `S9_GATE_BINDING_INCOMPLETE`; mismatched `--config` vs `--s9-feishu-config-path` fails closed with `S9_FEISHU_CONFIG_MISMATCH`.

---

## 5. INT-04: Four-Checkpoint Fresh Delivery Gate

When `FeishuSender.send(..., s9_gate=..., s9_cycle_id=...)` executes (for both Card A and S9-bound Card B `send_analysis`):
1. **Checkpoint 1 — Pre-Visibility & Pre-Render:**
   - Calls `intent = active_gate.prepare_publication_intent(active_cycle_id, card_id=card_id, ...)` BEFORE reading `decision.sqlite` or rendering.
   - Reads `card = facade.card_detail(card_id)` and immediately runs `active_gate.recheck_publication_intent(intent, expected_card_id=card_id, card=card)` BEFORE `render_card(...)`.
   - On `live_feishu=False`, returns `DRY_RUN` with non-authoritative metadata (`send_authority_granted=False`).
2. **Checkpoint 2 — Pre-Token (`_send_rendered` `revalidate()` #1):**
   - After `outbox.prior_result(key)` confirms no prior terminal/attempted row, runs composed `require_deliverable(facade, card, radar_v2=radar_v2)` + `active_gate.recheck_publication_intent(...)` + `active_gate.verify_delivery_target(receive_id=config.receive_id, feishu_config_sha256=loaded_config_sha256, intent=fresh)` BEFORE opening TLS or requesting Feishu `tenant_access_token`.
3. **Checkpoint 3 — Post-Token / Pre-Claim (`_send_rendered` `revalidate()` #2):**
   - Immediately after fetching `tenant_access_token` and BEFORE `outbox.claim(key)`, re-runs the full composed `revalidate_s9()` check.
   - Revocation, expiry, drift, or card supersession during token fetch aborts with **zero** outbox row and **zero** message POST.
4. **Checkpoint 4 — Post-Claim / Pre-POST (`_send_rendered` `post_claim_revalidate`):**
   - Immediately AFTER `outbox.claim(key)` commits `'ATTEMPTED'` and IMMEDIATELY BEFORE `post_json(..., MESSAGES_PATH, ...)`, re-runs the full composed `revalidate_s9()` check.
   - If Checkpoint 4 fails (revocation, expiry, drift, supersession, destination mismatch):
     - **Zero** message POST is sent.
     - `outbox.finish(key, "FAILED")` records terminal `FAILED` (if `finish` itself fails, `'ATTEMPTED'` remains and resolves to `UNKNOWN_DELIVERY`).
     - Any subsequent `send()` for the same `DeliveryKey` returns `FAILED` / `UNKNOWN_DELIVERY` immediately with **zero** automatic retry.

---

## 6. INT-05: Product Visibility vs Immutable Historical Audit & Card A/B Separation

### 6.1 S9-Gated Current Product Visibility
When `AgentFacade` is constructed with `s9_gate`:
- `latest_cards`, `card_detail`, `market_context`, `episode_history(..., audit_history=False)`, `query("analysis")`, `quant-bridge render`, and `quant-bridge send` ALL require fresh S9 verification (`prepare_publication_intent` + `recheck_publication_intent`).
- Cards outside `intent.production_card_ids`, shadow cards (`SHADOW`, `SHADOW_OBSERVATION`, `SHADOW_ONLY`, `SHADOW_EVAL_ERROR`, or `s9_known_shadow_card_ids`), and partial/halted/blocked/unresolved/revoked cycles fail closed with **zero silent fallback** to unfiltered `CoreJournalReader`.
- `query("analysis")` and `FeishuSender.send_analysis` additionally verify that every fact `card_id` in the analysis artifact belongs to fresh S9-verified `production_card_ids` so Card B can never bypass S9 product visibility or expose shadow/unapproved cards.

### 6.2 Immutable Historical Audit & Replay Preservation
- Forensic audit and deterministic replay remain accessible even when the current S9 cycle is partial, halted, or revoked:
  - `AgentFacade.audit_cards(symbol=...)` and `AgentFacade.audit_card_detail(card_id)`
  - `AgentFacade.query(kind, ..., audit_history=True)` and `quant-bridge query --audit-history` for `kind in {"card", "episode", "events", "health", "replay"}`
  - `AgentFacade.verify_replay(...)` (uses `audit_card_detail` + `quant_core.cli.replay`)
  - Low-level B2 audit CLI (`quant cards`, `quant inspect`, `quant replay`) and `StrategyJournalV2Reader` / `CycleReceiptReaderV2`
- Requesting `audit_history=True` on live product visibility kinds (`latest`, `market_context`, `analysis`) fails closed with `BridgeError("AUDIT_HISTORY_UNSUPPORTED_FOR_KIND")`.

### 6.3 Card A / Card B Independence & Proactive AI
- Card A (`feishu_card.py` + `FeishuSender.send` + `bridge_outbox.sqlite`) and Card B (`analysis_card.py` + `FeishuSender.send_analysis` + `analysis-outbox/bridge_outbox.sqlite`) remain completely independent renderers and outboxes.
- Proactive AI (`run_analysis.py`) remains disabled and untouched.

---

## 7. INT-06 & INT-07: Real Verifier Coverage & Default B2 Invariance

- **INT-06:** `tests/phase02/test_s9_product_integration.py` exercises real `StrategyRuntime.verify_cycle_publishable` over synthetic durable SQLite receipts, selection, and approval fixtures (including canonical digest ordering, `checked_at_utc`, explicit approval binding, `recovery_identity_id`, trusted destination, `NEXT_GENERATION_PENDING`, revocation/expiry/drift, shadow rejection, duplicates, tampered/cached intent rejection, and zero-write read-only verification).
- **INT-07:** When S9 is disabled (no `s9_gate`, no `--s9-*` flags, `s9_binding=None`), all B2/CLIENT-01 paths (`quant`, `quant-bridge`, `AgentFacade`, `FeishuSender`, `run_radar`) preserve exact pre-G1 behavior and output shapes.

## 8. G1-C Product Activation and Entry Points

S9 product use is opt-in per operator state. The fixed discovery record is
`<operator-state>/s9-product.json`, a single-link regular file owned by the
operator with mode `0600` under the private state directory. Its JSON object has
exactly four keys.

| Key | Value |
| --- | --- |
| `schema` | `QUANT_S9_PRODUCT_ACTIVATION_V1` |
| `selection_path` | Canonical absolute path to the protected strategy selection |
| `approval_path` | Canonical absolute path to the existing S9 Owner approval |
| `release_manifest_path` | Canonical absolute path to the pinned release manifest |

The operator state fixes `config.json` and `feishu.json`. The S9 writer root is
`<radar_state_path(operator-state)>/s9`. Its dedicated private directory records
prior initialization, including before the first receipt is committed. An absent
record permits B2 on a never-initialized state. The private S9 directory without
the record is a stop. A present record with a missing, linked, or unsafe
directory also stops. Readers check canonical names without following symlinks
and re-read the protected record during S9 operations. The existing S9
selection approval binds the selection, config, release and Feishu bytes. Radar
also verifies that its existing Owner dispatch approval binds the same config,
release, Feishu digest and destination.

Separate operational approval is required to provision or migrate the state.
Provisioning and rollback must be quiesced and preserve the activation history.
Removing the record alone cannot re-enable B2. Deliberate deletion of both the
record and its entire S9 state by the filesystem owner is outside the detection
boundary.

### Radar production and recovery

V2 recurrence and V2 Field dispatch validate the protected binding before
reserving the existing cadence slot. The S9 path uses the same Core personal S3
collector, config pin, venue alignment, retry and ledger checks. It calls a
protected in-process collection path under Core's existing operator lock.
The ordinary Core CLI has no collection-only switch. Standard scan, decide and
evaluate stop on enabled or unreadable activation instead of writing B2. The
ordinary read-only Core audit and replay routes remain available.

Radar uses the exact durable scan and publication digest. The scheduler tick
bounds the bar cutoff. S9's causal boundary uses the actual durable publication
visibility time. The StrategyRuntime acquires the existing operator and S9
writer locks for evaluation. Radar reads eligible cards from the matching
terminal receipt and passes the complete protected paths and exact cycle ID to
the Bridge subprocess. The active path never enqueues proactive analysis.

When an unresolved receipt exists, Radar attempts exact reconciliation before
any fresh collection. It binds the scan recorded by the hashed pre-cycle
baseline, the original publication and approved selection, and the persisted
recovery identity. For a crash before a step receipt, the runtime verifies the
hash-chained pre-cycle baseline and proves the durable committed set during
reconciliation. One invocation recovers the existing cycle only. A later
cadence slot can collect after recovery succeeds. Recovery does not initiate
catch-up delivery. Invalid, revoked, expired and ambiguous state suppresses
publication or stops reconciliation.

### Current visibility and delivery

Bridge and Hermes discover S9 through the fixed state record. On activated
state, explicit S9 CLI flags cross-check the protected paths and current cycle.
The current verifier checks approval, receipt identity, source provenance,
freshness and the eligible card set. It rechecks the record and cycle at the
existing sender checkpoints, including after an outbox claim. The physical
delivery key, provider UUID, outbox schema and terminal retry rules are the
existing ones. Active events and health use only current eligible cards.
Historical audit and replay remain explicit. Hermes requires a captured,
paired human turn, keeps manual events redacted and gates feedback card
references. The older optional verifier interface remains available on state
with neither an activation record nor an initialized S9 directory.

The locks are advisory. The operation spans separate durable stores, and a
residual race remains between the final check and external message POST.
