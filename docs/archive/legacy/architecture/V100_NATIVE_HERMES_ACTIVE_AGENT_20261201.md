> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Native Hermes Active Agent Architecture

Revision: 2026-12-01
Status: ISOLATED_PLUGIN_REGISTRATION_ACCEPTED / UNEXPECTED_GATEWAY_ACTIVE / START_ORIGIN_UNKNOWN / RUNTIME_NOT_VERIFIED

Current status is controlled by the [V100 Active Checkpoint](../project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md).

## 1. Product architecture

~~~mermaid
flowchart TD
  M[Bounded PUBLIC_MARKET acquisition] --> C[Deterministic quant_core]
  C --> J[Core decision journal / durable receipts]
  C --> A[Deterministic Card A]
  C --> Q[Scoped analysis queue]
  Q --> H[Native Hermes loop and Runs API]
  H --> T[quant-s5 tools and hooks]
  T --> P[Validated analysis artifact]
  P --> B[Card B, currently disabled]
  A --> F[Feishu adapter / Outbox]
  B --> F
  U[Human-origin Feishu query] --> H
  H --> U
  N[Local manual journal] --> T
~~~

The model is not the market-state authority. quant_core owns deterministic admission and decisions. The bridge owns presentation, human-origin interaction and controlled delivery. Hermes provides the native Agent Loop, provider authorization, session and tool lifecycle. Do not create a second general-purpose Agent Harness.

## 2. RC3 plugin registration — accepted isolated scope

Plugin files:
- <PRIVATE_LOCAL_PATH>
- <PRIVATE_LOCAL_PATH>

Five registered tools:
1. quant_query
2. quant_feedback
3. quant_market_context
4. quant_account_overlay
5. quant_manual_journal

Two hooks:
- pre_gateway_dispatch
- pre_tool_call

A2-R-LITE Phase 2 evidence:
 <PRIVATE_LOCAL_PATH>

Evidence seal:
 de1827aba48b982ae9ac134bf1066369af5a1c8516c315dd25a8b39195e8ccf9 (5/5).

Neon receipt:
 QA-RECEIPT-NEON-A2R-LITE-PHASE2-20261130.

Sol Controller closeout:
 CTRL-CLOSEOUT-SOL-A2R-LITE-20261130.

Disposition:
 CONTROLLER_ACCEPTED_A2R_LITE_ISOLATED_SMOKE_TEST_ONLY.

The isolated temporary profile produced one F03_POST_PUBLICATION record for quant-s5 1.0.0rc3. Supplemental verification confirmed 62 pinned plugin manifests, no missing expected entries, no unexpected enabled entries, five tools, two hooks and no adapter activation. No messaging platform was enabled.

The manager reached the bounded 60-second timeout; systemd-run exit was 1. Teardown was verified and the unit/cgroup/scratch paths were absent. This was accepted as a one-shot isolated plugin load/register smoke test only.

It does not prove:
- production hermes-gateway.service startup or runtime;
- actual Feishu connection, delivery, human-origin query or callback behavior;
- live provider requests or cache savings;
- Card B delivery, proactive AI safety or physical upstream budget enforcement;
- private account reads or trade execution.

## 3. Current production deployment state

M2 A2-I TXN-LITE installed RC3 and Sol QA accepted the stopped state at 2026-12-01T02:22:49Z. Active RC3 inode is 1046296; preserved RC2 inode is 1402437. A later direct read-only observation at 2026-12-01T02:56:12Z found hermes-gateway.service active/running with MainPID=[private runtime identifier] and start timestamp 2026-12-01T02:39:02Z. Start origin is unknown; no later M3 authorization was found. This is not accepted production runtime proof. See [Unexpected Gateway Startup Drift](../project/V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md). Neon M2 Controller closeout remains required. Do not start, stop or restart the service without explicit Owner authorization.

The four S6 field service/timer units remain ABSENT. The plugin's isolated registration does not activate Radar scheduling.

## 4. Hermes-native integration principles

- Reuse Hermes' native Agent Loop, provider auth, session model and Runs API.
- Keep human-origin and proactive automation principals separate.
- Session/cache identity is not a trusted principal identity.
- Preserve Card A independently from Card B. A model-generated explanation must not rewrite the deterministic Card A.
- Store immutable analysis artifacts and provenance before any later Card B delivery.
- Never infer cache hits or cost savings from session continuity alone.
- Use exact tool allowlists and fail-closed hook validation.
- Do not make a live model, Feishu or private-account call without the exact Owner-authorized task.

## 5. Proactive AI blockers — unchanged

| Finding | Required resolution |
|---|---|
| F01 — hard budget | Physical fail-closed upstream budget enforcement; ignored pre_api_request returns and auxiliary/retry paths must be bounded |
| F02 — principal | Trusted human/automation principal binding; per-run session key is not a stable trusted principal |
| F03 — telemetry | Preserve UNKNOWN/null with provenance; separate main/retry/auxiliary usage; no inferred cache benefit |
| F04 — memory | Prove permanent memory/skill isolation; a tool denylist alone is insufficient |
| F05 — delivery | Separate authenticated AI sender, immutable artifact persistence and follow-up identity |
| F06 — sandbox | Prove scoped credentials, bounded egress and effective filesystem isolation |

Proactive AI remains disabled. The existence of proactive_analysis.py, hermes_runs_client.py or analysis_card.py is not an activation signal.

## 6. Mainline simplification

The custom C launcher, hand-written seccomp BPF and pivot_root P2-H path is sunset and archived. Do not revive it for the personal MVP. The standard temporary systemd isolation used by A2-R-LITE was sufficient to establish the narrow plugin registration fact.

Future production startup must use the normal Hermes/systemd service path under a separately authorized M3 task, not the isolated temporary profile. M3 must remain stopped until M2 Controller closeout and a separate exact Owner grant.

## 7. Non-goals and hard boundaries

PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled; S9 default-off; Proactive AI disabled; HOLDOUT locked. No live Feishu, provider, private account, scheduler, service or trading action is authorized by this architecture document.
