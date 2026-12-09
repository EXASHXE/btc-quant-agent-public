# QUANT AI Advisory V3 — staged release and rollback guide

Lifecycle: offline candidate only. This document is not an activation approval.

## Configuration

The example at advisory-v3.example.json is the canonical shape. Keep automatic review disabled until a separate Owner authorization explicitly approves the provider, budget, runtime isolation and staging verification.

Required V3 fields:
- skill_directory: approved absolute directory containing the versioned quant-advisory skill and all references.
- daily_call_cap: shared daily cap for manual and automatic V3 provider invocations.
- tiers: FAST and STRONG input/output/time ceilings and timeouts.
- cooldown_seconds: shared per-symbol automatic cooldown (manual explicit intent can override while updating the shared cooldown record).
- auto.enabled: false by default.
- auto.poll_interval_seconds: 15 by default; bounded to 5–300 seconds.
- auto.periodic_enabled / auto.material_enabled: independent trigger controls.

Provider and model identifiers are read from the existing configured provider/model policy. Do not add guessed model names or credentials to this example.

## Staged deployment sequence (not performed)

1. Reconcile the public-history path with the concurrent Radar integration and independently review the final candidate.
2. Confirm provider availability, allowed model identifiers, runtime sandbox/isolation, skill directory permissions, request/response limits and the approved spend cap in an isolated staging environment.
3. Deploy through the normal approved release pipeline with automatic review still disabled.
4. Verify deterministic card delivery remains independent of AI availability.
5. Verify manual V3 request admission, durable job recovery, output verification, original-card PATCH, provider ACK and revision reconciliation on MARKET, INSPECTION and CANDIDATE surfaces using test/staging messages.
6. Obtain a separate Owner activation authorization before enabling any live provider invocation or automatic review.
7. If automatic review is approved, enable auto.enabled only after the above checks. Start with the bounded poll interval and approved shared daily cap/cooldown; monitor invocation counts, timeouts, stale skips, verifier failures and delivery reconciliation.

No production deployment, provider call, live PATCH, ACK or automatic activation was executed by the Stage 1/2 worker.

## Rollback

1. Disable auto.enabled and restart/reload only through the approved operational process.
2. Disable the V3 route or restore the previously approved gateway configuration/code revision if V3 itself must be rolled back.
3. Preserve the additive V3 review tables and watermark for audit/recovery; do not delete or rewrite the shared CLIENT05 ledger during rollback.
4. Confirm the deterministic V6.11 card path is healthy and AI requests are no longer admitted.
5. Record the exact rollback revision and verify the live route has returned to the pre-V3 behavior.

The schema changes are additive. Do not roll back by modifying Core journal integrity, quant_transport, Radar scheduler/collector, Frozen B2, HOLDOUT, S9, F2-B or TRADE_MODE.

## Known integration dependencies and release blockers

- Radar integration must reconcile public_history_4h.json path ownership before combined release.
- Genuine provider/model availability and runtime isolation have not been established.
- Genuine provider output quality has not been scored.
- Live Feishu original-card PATCH/provider ACK and revision reconciliation have not been run.
- Independent QA of the Stage 1/2 delta and separate Owner activation authorization are required.
