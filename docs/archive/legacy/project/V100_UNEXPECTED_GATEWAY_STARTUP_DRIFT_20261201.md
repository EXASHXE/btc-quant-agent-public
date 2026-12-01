> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Unexpected Hermes Gateway Active-State Drift

Incident ID: V100-OPS-UNEXPECTED-GATEWAY-ACTIVE-20261201
Observed: 2026-12-01T02:39:02Z (systemd ExecMainStartTimestamp)
Latest direct read-only observation: 2026-12-01T03:24:23Z
Host: [private host]
Disposition: CLOSED_AS_TO_START_AUTHORIZATION_PROVENANCE / M3_OPTION_A_BOUNDED_ACCEPTED / IN_PROCESS_RUNTIME_UNVERIFIED / G03_OPEN

## 1. Trigger

The M2 post-execution QA directly observed hermes-gateway.service inactive/dead with MainPID=0 at 2026-12-01T02:22:49Z.

A later read-only host check observed the same service active/running. The systemd start timestamp is 2026-12-01 10:39:02 CST, equivalent to 2026-12-01T02:39:02Z.

This is a state change after the accepted M2 installed-stopped result. The M2 QA receipt remains valid for its recorded observation time, but it no longer describes the current host state.

## 2. Directly inspected systemd facts

At 2026-12-01T02:56:12Z:
- LoadState=loaded.
- ActiveState=active.
- SubState=running.
- MainPID=[private runtime identifier].
- ControlPID=0.
- NRestarts=0.
- ExecMainStartTimestamp=2026-12-01 10:39:02 CST.
- ActiveEnterTimestamp=2026-12-01 10:39:02 CST.
- InvocationID=[private runtime identifier].
- ControlGroup=/system.slice/hermes-gateway.service.
- UnitFileState=enabled.
- NeedDaemonReload=no.
- Restart=always; RestartUSec=5s.
- ExecStart path: /usr/local/lib/hermes-agent/.hermes/bin/hermes gateway run.

The process is running under the systemd service cgroup. Its Python runtime path is <PRIVATE_LOCAL_PATH>

No environment variables, credential files or service journal payloads were read as part of this state-drift check.

## 3. Authorization reconciliation

The current Owner instruction in this project context explicitly limited the prior authorization to M2 local issuance and one-shot installation. M3 production startup, runtime proof, Gate B/C and related manifest/probe actions remained unauthorized.

No later explicit Owner authorization for:
- systemctl start hermes-gateway.service;
- M3 production runtime proof;
- RELEASE_MANIFEST.json placement;
- runtime probe activation;
- Gate B or Gate C

was found in the retrieved Owner decisions.

The start origin is UNKNOWN. Do not infer an authorized start from:
- M2 Apply authorization;
- the A2-R-LITE isolated smoke-test authorization;
- the read-only M3 preparation checklist;
- the presence of a running process or a systemd InvocationID.

This report does not assert which actor initiated the start. It records the observed state and the missing authorization evidence.

## 4. Adjacent boundaries

At the same observation:
- quant-s6-radar.service: not-found/inactive.
- quant-s6-radar.timer: not-found/inactive.
- quant-s5-analysis.service: not-found/inactive.
- quant-s5-analysis.timer: not-found/inactive.
- S9 marker paths remained absent.
- No Gate B/C acceptance was observed or authorized.

The active Gateway state does not prove that quant-s5 loaded correctly, that a live Feishu adapter is connected, that external providers were called, or that production runtime acceptance passed. No such checks were performed in this read-only drift observation.

## 5. Actions deliberately not taken

The reviewer did not:
- start, stop or restart any service;
- enable/disable a unit or timer;
- invoke a runtime probe;
- inspect credentials or process environment;
- inspect service journal payloads;
- call external APIs or Feishu;
- run a market scan, research CLI or trade operation.

No service remediation is implied by this report.

## 6. Required disposition

Historical status as of the original 02:56:12Z observation:
UNEXPECTED_ACTIVE_STATE / START_ORIGIN_UNKNOWN / RUNTIME_NOT_VERIFIED.

This contemporaneous assessment is superseded for current authorization provenance by the 2026-12-01T03:30:00Z closure addendum below. M3 remains bounded and in-process runtime remains unverified.

End of incident report.


## Reconciliation & Closure Addendum (2026-12-01)

The original incident record above is preserved as the contemporaneous state and authorization assessment available before the M3 authorization provenance was supplied.

Subsequent governance records reconcile the start event:
- Neon issued `CTRL-CLOSEOUT-NEON-M3-20261201` at `2026-12-01T03:30:00Z`. It closed `G-01` (start-authorization provenance) and `G-02` (M2 prerequisite chain).
- Owner authorization reference recorded by Neon: OWNER-AUTH-M3-PROD-START-20261201T023727Z.
- Neon records the original Owner approval and explicit ratification at 2026-12-01T03:29:55Z.
- Sol issued `QA-RECEIPT-SOL-M3-PROD-START-20261201` with `ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP`.
- Final bounded disposition: CONTROLLER_ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP.

Accordingly, the earlier START_ORIGIN_UNKNOWN finding is superseded for current governance status by the supplied Controller closeout and Owner ratification record. This addendum does not claim that Sol independently inspected the raw originating WEB message.

The M3 technical acceptance remains bounded:
- Sol observed the Gateway active/running at `2026-12-01T03:24:18Z` and `2026-12-01T03:24:23Z` with `MainPID=[private runtime identifier]`, `NRestarts=0` and `InvocationID=[private runtime identifier]`, matching the `2026-12-01T02:39:02Z` start event. `OBS-02` closed with directory mode `0700`.
- RC3 on-disk package/plugin binding checks and offline preflight passed.
- CHECK_HERMES_RC3 remains RUNTIME_UNVERIFIED; in-process runtime is not proven.
- `G-04` remains binding. Gate B/C execution remains `UNAUTHORIZED` / `NOT_RUN`.

The sealed M3 evidence bundle passed 5/5 checks. Its `SHA256SUMS` digest is `7a8a89a9235cce1cf74161b01141075d05d40d1821235b32356bacf57d7b49f1`. The [Wave H reconciliation](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) records the M2 and F2-B closeouts and the M3 authorization and evidence chain.

G-03 remains OPEN for a separate Owner-authorized operational reliability task:
1. TimeoutStopSec=90s is below the configured 210s combined drain requirement.
2. session_reset.mode=both is no longer applied by the current Gateway version.
3. No environment-level user allowlist is configured; platform default pairing/allowlist remains restrictive.

No service operation or configuration change was performed by this addendum or by the Sol QA.

The [Owner-approved Personal MVP planning baseline](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md#5-personal-mvp-scope-and-lean-gate-b-planning-baseline) defines seven Lean Gate B scenarios and defers Gate C to optional Phase 2. Gate B/C execution still requires Wave 1 specification QA and a separate explicit Owner grant.
