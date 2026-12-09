# V6.11 Radar + AI Advisory V3 Integration Handoff

Task: `PKG-V611-RADAR-AI-ADVISORY-INTEGRATION`

Lifecycle: `IMPLEMENTED_STAGED_NOT_ACTIVATED`

QA status: `PENDING_INDEPENDENT_CROSS_FAMILY_QA`

## 1. Integration lineage

- Integration branch: `feat/v611-radar-ai-advisory-integration`
- Integration worktree: `/root/workspace/quant/worktrees/v611-radar-ai-advisory-integration`
- AI V3 source branch: `feat/v611-ai-advisory-v3`
- AI V3 source HEAD: `3590c1e164c1f46d1c6d215ef165f6056ebcbc6f`
- Radar source branch: `feat/v611-radar-perf-01`
- Radar source HEAD: `07fdf0fb0b334762e757d3accc0504db624da1de`
- Common base / main at integration start: `c84ca117923b08ffbbbd7d4a3254e4206184cc72`
- Merge commit: `eea88d86bb6b28e815420d85dbf531393ff1dd12`

The two source branches were clean and their changed-file sets did not overlap. They were merged into a new integration branch. Neither source branch nor `main` was modified.

## 2. Implemented integration fixes

### R01 — Radar Card Context path

Updated `AgentFacade.market_context()` to resolve the Radar runtime state with the existing canonical `radar_state_path(self.state)` before calling `read_card_context()`.

This aligns the consumer with Radar's actual producer location:

`<operator-state>-radar-v2/radar-v2/card-context/`

The existing `radar_state_path()` API is reused. No parallel resolver or new hardcoded path was introduced.

### B03 — Public history path consistency

Retained the existing V3 Workspace design:

- V3 enabled: `workspace_state/public_history_4h.json`
- V3 disabled: `state/public_history_4h.json`
- `facade.public_history_path` remains the shared injected path.

Added tests covering:
- V3 enabled/disabled path selection.
- `Client05Interaction.capture_latest()` reading the facade-injected history path.
- `HistoryRefresher` writing through the same injected path.
- Real `project_publication()` execution against an isolated genuine-shaped offline publication, with 4H bars verified through `read_projected_bars()`.
- Same-process duplicate suppression and fresh-process `HistoryRefresher` reconstruction of the projection.

No second JSON copy was introduced. The Radar Runtime State is not used as the owner of this Relay-derived public-history projection.

### R05 — Wall-clock freshness gate

Added an explicit automatic-review admission check before building an AI Evidence Bundle:

`0 <= clock_ms - view.as_of_ms <= SUMMARY_MAX_AGE_MS`

A stale or future-dated but internally consistent publication cannot be packaged or admitted for a new automatic model invocation. The publication watermark can still advance, preventing repeated attempts against the same stale publication.

The existing request expiry and downstream current-publication checks remain in place.

## 3. Protected boundaries

No changes were made to:

- V6.11 deterministic card rendering or frozen UI source.
- Radar Collector, scheduler, RollingCache or performance hot paths.
- Core Journal, historical Card IDs or publication identity.
- Source Identity / Lineage formats.
- Physical Operator State or Radar Runtime State directories.
- systemd units, installation scripts or production configuration.
- TRADE controls.

No production service was restarted. No live AI provider was called. No production activation, card delivery or trading action was performed.

## 4. Regression evidence

The following targeted suites completed with exit code 0:

- `test_s6_bridge.py`
- `test_s6_hermes.py`
- `test_v611_advisory_v3.py`
- `test_v611_production_route.py`
- `test_radar_journal_checkpoint.py`
- `test_v15_client05_premium.py`
- `test_v15_client05_sol.py`
- `test_v15_v6_integrated_terminal.py`
- `test_v6_unified_feishu_ingress.py`
- `test_v15_v6_signed_gateway_route.py`
- `test_i2_event_llm_gate.py`
- `test_i3_layer2_readonly_account.py`
- `test_s6_integrate.py`
- `test_s6_shadow.py`
- `test_stage8_agent_eval.py::test_wavec_f01_real_s6_sidecar_delegation_and_three_symbol_loop`
- `test_i1_monitoring.py` excluding `test_local_proxy_reuses_one_verified_tls_tunnel`
- `test_v13_client01_runtime_integration.py`
- `test_v61_public_history.py`
- `test_stage8_account_overlay.py`
- `test_w2_p1_arch_simplification.py::test_legacy_facades_keep_native_market_result_and_card_id`

Also passed:
- `git diff --check`
- Python bytecode compilation for all modified Python source and test files.

### Test environment note

The full `test_local_proxy_reuses_one_verified_tls_tunnel` case was not counted as a pass: its PTY child process could not import `quant_core` in this uninstalled worktree environment. The remaining `test_i1_monitoring.py` cases passed. The test harness's temporary `quant-bridge` wrapper used for CLI subprocess tests was removed after each run.

## 5. Relationship to PKG-V15-STATE-PORTABILITY-NORMALIZATION

This integration intentionally does not implement P0–P8 portability work.

The only P1 overlap is the path abstraction boundary. This integration reuses the existing `radar_state_path()` and `facade.public_history_path` interfaces. Future RuntimePaths work should wrap or replace these interfaces centrally rather than adding a competing path resolver or changing the current data ownership.

Do not perform V080/Radar V2 physical directory migration as part of this integration.

## 6. Required independent QA

Independent reviewer must verify:

1. The two source branches are included without modifying their original refs.
2. Radar Context is read from the canonical Radar runtime root for all five configured symbols.
3. Missing, corrupt, stale and mismatched context still fail closed.
4. V3 Workspace and non-V3 State history paths are selected consistently by writer and consumers.
5. Automatic review rejects wall-clock stale publications before bundle admission.
6. Existing AI V3 Evidence Bundle publication binding and deterministic V6.11 UI remain unchanged.
7. Radar performance and Journal/Card ID invariants remain intact.
8. No TRADE activation, provider invocation or production side effect is introduced.

Do not self-accept this integration. Do not merge to main, activate V3, restart production services, or change TRADE settings until independent QA and separate Owner authorization are recorded.
