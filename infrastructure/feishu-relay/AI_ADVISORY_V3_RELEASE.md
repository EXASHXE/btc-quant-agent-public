# AI Advisory V3 candidate integration and rollback

Status: PARTIAL_IMPLEMENTED_OFFLINE. Not authorized or ready for activation.
Production base c84ca117923b08ffbbbd7d4a3254e4206184cc72; kickoff
8aad90872212425bd65a8cafa174d5ec05d389d3. Frozen UI e7df491.
The example is a configuration fragment catalog, not a runnable unified config.

## Offline deployment preparation

1. Verify the exact reviewed source SHA and evidence SHA256SUMS. Integrate only
   after the independent reviewer has accepted the delta and Owner has
   authorized integration with RADAR-PERF-01. Do not overwrite its work.
2. Build/stage the bridge and relay in a separate installation; copy the
   versioned quant-advisory skill directory and all references as an immutable
   asset. Pin its path and verify its content digest. Do not edit live config.
3. Retain existing unified production config and pairing; advisory and
   card_update remain {"enabled":false}. Existing deterministic delivery,
   callback navigation, public-only mode and disabled trade routes must pass.
4. In a separately approved environment, verify actual provider/model names
   against the installed native Runs backend without speculative model IDs.
   Verify no private memory/tools/retrieval and session isolation at provider
   runtime. The application instructions are not a hard sandbox guarantee.
   Verify provider billing/session token controls before any spend.
5. Only with separate Owner authorization and closed remaining gaps, select
   the example's advisory fragment, replace every placeholder with validated
   operator values and put it under environments.production.advisory. The V3
   config uses the existing policy and dedicated client05_reviews_v3.sqlite.
   Use one active advisory configuration; do not run legacy and V3 on the same
   budget concurrently. Daily cap shown is a proposed starting cap, not approval.
6. PATCH must remain disabled until separately accepted. Enabling requires
   approved Feishu config and exact SHA256, native card update permission,
   matching app and original chat, verified provider-ACKed anchor and approval.
   Market/inspection revisions are tracked in the review ledger; candidate
   revisions use the existing CardUpdateOutbox. Never blindly replay ambiguous
   writes. Test real ACK and reconciled revisions separately.
7. Observe public-history cache producer and consumers: V3 selects a scoped
   workspace cache; baseline deterministic route retains its existing path.
   Confirm freshness and missingness before judging advisory quality.

## Rollback

Disable new advisory admissions and card updates by restoring the approved
baseline configuration; drain or explicitly cancel queued work with no new
provider attempts. Reconcile CLAIMED/AMBIGUOUS writes independently before
resuming writes; unknown outcomes are not automatic retry authorization.
Retain V3 ledger and evidence read-only. Stop candidate process; restore
previous reviewed package/config and restart baseline through Owner-approved
procedure. Legacy ledger remains separate; do not attempt schema downgrade or
copy pending V3 jobs into it. Reconfirm deterministic send/navigation, original
message state, absence of AI calls, TRADE_MODE=DISABLED and layer2 off.
No procedure in this file was applied to production.

## Remaining integration dependencies

Automatic material-event/periodic producer and durable watermark/system
principal adapter not connected. No fabricated user-origin callback should
substitute for system authorization. Reuse existing event bus/summary delivery
hooks after coordination; no Core or Radar hot path changes in this delta.
Implement budget/cooldown/dedup across automated and manual requests; verify
rollback budget continuity across ledger namespaces. Real availability, model
timeouts and provider ACK require authorized environment testing. The verifier
checks references and lexical/numerical constraints, not general semantic
entailment of every Chinese claim. Evidence pack volume behavior is 4H OHLCV
proxy, not true orderflow; deeper volume, relative strength and approved
historical knowledge coverage remain to be assessed. Cross-family QA required.
