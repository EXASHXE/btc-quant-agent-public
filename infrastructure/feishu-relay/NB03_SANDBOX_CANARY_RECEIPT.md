# NB-03 Sandbox canary implementation receipt

Status **BLOCKED / PARTIAL**.

Baseline `207dd4f1e2b148382b6d94688365ca5c0753de8c`. Candidate branch
`fix/v15-gh5-nb03-sandbox-ai-patch-canary-20261210`.

The candidate uses the installed unified ingress's configured Sandbox
audience and signing boundary. A protected overlay pairs the explicit
inspection with one acknowledged summary delivery and one fresh READY
publication. The SDK callback queues the authenticated click. A one-shot
worker processes that queue using Advisory V3, then uses the original message
ID and revision-1 claim to request a PATCH. The provider result, revision
disposition and transport digests are persisted in the same review transaction.
An identical sender request reads its existing send receipt. The four-minute
freshness bound applies through callback admission and PATCH dispatch.

The relay changes are in `sandbox_canary.py`, `send_sandbox_overview.py`,
`run_feishu_unified_ingress.py`, `run_feishu_long_connection.py` and
`stage_sandbox_market_snapshot.py`. Bridge changes cover `ai_workspace.py`,
`client05_cards.py`, `client05_interaction.py`, `hermes_runs_client.py`
and `outbox.py`. Regression coverage is in
`test_v6_sandbox_advisory_canary.py` and `test_v6_sandbox_market_snapshot.py`.

## Live prerequisites

- The supported snapshot staging command returned
  `SNAPSHOT_PRODUCER_MANIFEST_NOT_READY` and removed the incomplete staging
  directory. The active Radar installation has neither the READY publisher
  nor its installed Python module. The active recurrence approval binds
  `RELEASE_MANIFEST.json`, which pins the deployed Radar script at
  `022e7578a86c9265260bfa80289bf9faaa77b2311b01cb233889d1e1c737afbd`.
  A formal Radar release and matching recurrence approval are needed to
  supply the genuine READY manifest.
- The protected Sandbox-specific send/PATCH config required by the candidate
  was absent at the checked location. The existing ingress restricts IP
  access to loopback. Candidate deployment needs the scoped host worker and
  a Sandbox credential binding for the approved Feishu transport.
- The deployed Production gateway differs from the candidate's base. A
  live activation must preserve the installed Production code and behavior.

The prior Skill 3.0.1 model receipt covers four real Gemini 4 Hydrogen checks.
This run has no Feishu message identifier, joined Hermes execution
attestation, PATCH ACK, revision reconciliation or live retry observation.
Sandbox provider mutations during this run total zero.

## Offline validation

The focused suite passed 163 tests on the WSL host. The tests used offline
fixtures for both provider APIs. The installed Radar preflight passed all six
checks, including approved-release verification, and verified the timer.
Ruff passed on the changed Python files. The repository scan reported 776
diagnostics at both the base and candidate, with zero new diagnostics.

The full offline suite ran 2,129 tests. It recorded 2,119 passes, 10 failures,
zero errors, zero skips and zero non-loopback attempts. All ten failure IDs
appear in the R1.2 baseline evidence. Two other recorded baseline failures
passed in this run. The full suite remains red, so the candidate stays on the
local branch.

```sh
scripts/qa/run_offline.sh \
  tests/phase02/test_v6_sandbox_advisory_canary.py \
  tests/phase02/test_v6_sandbox_sender_ack.py \
  tests/phase02/test_v6_sandbox_market_snapshot.py \
  tests/phase02/test_v6_unified_feishu_ingress.py \
  tests/phase02/test_v611_advisory_v3.py \
  tests/phase02/test_hermes_olympus_runs.py \
  tests/phase02/test_feishu_delivery.py --tb=short
scripts/qa/run_offline.sh --tb=short
```

## Production verification

The before and after checks reported the same ingress file SHA-256
`d7a16390a68f494b208fc9e5144bd4c8b424163008d0eb124475d47c0535cbbc`,
service PID and local Production summary, card-update and outbox ledger hashes.
Production advisory and its existing automatic trigger remained enabled.
Production card updates and Layer 2 remained disabled. No trading actions,
Production deployment, service restart, or Production card changes occurred
through this task. Independent Neon QA remains a separate gate.

| Production ledger | SHA-256 before and after |
| --- | --- |
| Summary delivery | `084d326cc08617f2670c784d94a2726ede3816183e8aeb362555be0a2720d8c9` |
| Card updates | `60a50e9b296ed274874a4b55ac49bdf3363876518819c768e96b7fb47192f693` |
| Outbox | `841a224099295cfb62b991b8926ee2aec498bb0549c2a1e934af4ec084a74156` |

The Production V3 review database changed later from
`8b450f273e1369b5cb56cdab05bcdc86b52aeecf22c753e562fc37c9c349f9a5` to
`c33bc2910361bb66b3da1ee6bfa5a501237ca3ab33fabc7eb964c1f99d1cee87`.
Its modification time matched the automatic advisory watermark update at
09:15:52 UTC. The latest review job was created at 05:20:51 UTC, and the
three delivery-ledger hashes above remained stable through the final check.
