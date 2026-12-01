> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current Hermes status is superseded by docs/architecture/V100_NATIVE_HERMES_ACTIVE_AGENT_20261201.md; retain this file for historical design provenance. Do not use this snapshot to infer current execution state or authorization.

# Native Hermes active agent and cache-aware contract

Revision: 2026-11-30
Status: DESIGN / OFFLINE EVIDENCE ONLY / NO LIVE PROVIDER OR CACHE CLAIM

Current status is controlled by the [V100 Active Checkpoint](../project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261130.md).

## Product architecture

~~~mermaid
flowchart TD
  R[Radar meaningful event] --> A[Deterministic Card A]
  R --> Q[Durable analysis queue]
  Q --> H[Native Hermes loopback runs API]
  H --> T[Dedicated session and scoped QUANT tools]
  T --> P[Validate and persist analysis]
  P --> B[Independent Card B]
  A --> F[Feishu]
  B --> F
  P --> U[Authenticated human analysis query]
~~~

Reuse Hermes provider authorization, native Agent Loop, sessions, tools and cache. No second harness, persistent broker or core patch is assumed. A stable declared X-Hermes-Session-Key is a conversation/cache input, not a substitute for trusted principal binding. Physical session lineage, run ID and profile remain distinct. No forged human origin. Card A remains independent; Card B is immutable and linked. No unknown retries.

## Wave H realignment — A2-R-LITE

The Owner-requested replacement for the custom C/seccomp P2-H route is a one-time isolated pre-deployment Gateway smoke test.

- Fresh non-secret HERMES_HOME/HOME and minimal test config.
- Non-root execution under a dedicated identity.
- env -i with explicit runtime allowlist.
- Exact RC3 quant-s5 payload staged read-only and checked against release pins.
- No real Hermes credentials, Feishu token, proxy secret, production config, DEV/Holdout database, production ledger or host IPC sockets such as DBus, Docker, journal and proxy sockets. Only test-private sockets may be exposed if demonstrably required.
- Filesystem boundary prevents access to real <PRIVATE_LOCAL_PATH> and unrelated research/workspace paths.
- Standard network namespace with only required loopback for hermes gateway run. If using unshare, bring lo UP with standard setup tools before dropping setup capabilities; verify lo is the sole interface with 127.0.0.1/8 and zero non-loopback/default/external routes or DNS path. Hermes itself receives no CAP_NET_ADMIN.
- Prefer verified systemd transient isolation: PrivateNetwork, PrivateTmp, ProtectHome, ProtectSystem=strict, explicit InaccessiblePaths, narrow ReadWritePaths, NoNewPrivileges and empty CapabilityBoundingSet. If using unshare, establish both network and mount namespaces plus explicit hidden/bind paths and privilege drop. If the filesystem boundary cannot be demonstrated, HOLD.
- Standard systemd/unshare/setpriv only, after verifying actual WSL support. No custom C launcher, custom seccomp BPF or pivot_root.
- One invocation, bounded timeout, no restart/reconnect/retry. Capture stdout/stderr directly; no native sd_journal_send requirement.

The test verifies the actual Hermes startup path reaches quant-s5 load and registration. If the minimal test configuration cannot reach that point, return BLOCKED_WITH_EVIDENCE; do not add real credentials or relax isolation.

A2-R-LITE is not a hostile-code sandbox, multi-tenant isolation, production egress policy, production runtime proof or deployment grant. A2-I APPLY and any production service start/runtime proof remain separately authorized. This smoke test does not prove live Feishu delivery, external provider calls, cache savings or proactive AI safety.

Design/preflight is R5 Light. The actual Gateway smoke test is R5 Ordinary under the existing shared heavy lock and must not overlap F2-B.

## Proactive AI blockers — unchanged

| Finding | Required resolution |
|---|---|
| F01 hard budget | pre_api_request return is ignored and exceptions are caught; tool caps do not bound retries/fallback/auxiliary requests. Physical upstream budget needs native fail-closed enforcement or UPSTREAM_HARD_BUDGET_UNENFORCEABLE. |
| F02 principal | _RunLaunch.approval_session_key returns run_id; HERMES_SESSION_KEY is per-run, not a stable declared key. Trusted admission/lease binding and race proof are required. |
| F03 telemetry | CanonicalUsage default zero can erase missingness. Preserve UNKNOWN/null with provenance; separate main/retry/auxiliary usage. Session continuity is not proof of prefix reuse, cache read or billing benefit. |
| F04 memory | Tool denylist does not prevent automatic review writes. Prove permanent memory/skill isolation or keep PROACTIVE_MEMORY_ISOLATION_UNVERIFIED. |
| F05 delivery | Existing FeishuSender.send loads deterministic card. AI sender/identity, persisted immutable artifact and authenticated follow-up remain separate requirements. |
| F06 sandbox | Analysis unit blocks network and operator directory. Scoped credentials and bounded egress need separate proof; no broad directory access. |

Proactive AI remains disabled. Offline tests do not prove native live provider behavior, cache savings or runtime delivery.

## Historical D1 delivery and A01 / P2-H evidence

The D1 offline Worker delivery used candidate commit 0d539f6cd29681c703a7196209cda770250b84ee and an exact 16-path scope. Run5 reported 739/739 checks and four wheels. These are historical Worker-reported delivery facts, not a live Hermes/provider/cache result or a substitute for the current scoped QA receipt.

A01/A2F2 was accepted only as a blocked dependency audit. Its static observations about service stop hooks, ExecReload and socket/dependency activation remain historical evidence for any future production service operation. They do not require continuing the custom launcher project.

P2-H's design contract was accepted with bounded corrections, while its actual design delivery was BLOCKED_WITH_EVIDENCE. A04-R1 synthetic launcher evidence and all prior manifests remain immutable. P2H-A1/A2/A3 were interrupted. The custom C/seccomp/pivot_root path is sunset; do not treat its synthetic evidence as actual Hermes runtime proof.

Native sd_journal_send is no longer a blocker for A2-R-LITE. This does not prove that host rsyslog forwarding is absent or that production logging is fully qualified.

[No live provider, cache, Feishu, deployment or production runtime result is claimed.]
