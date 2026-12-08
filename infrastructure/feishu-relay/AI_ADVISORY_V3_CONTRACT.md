# QUANT AI Advisory V3 — kickoff contract

Base: c84ca117923b08ffbbbd7d4a3254e4206184cc72.
V6.11 UI is deployed separately from the AI delta. Preserve its frozen visual
baseline e7df491. Existing Radar advisory configuration is not changed by this
workstream; the new ingress advisory and application PATCH remain disabled until
the joined production flow is validated.

The new candidate skill lives in quant_agent_bridge/hermes_assets/skills/
quant-advisory. It is not installed yet. The machine-readable design contract is
the initial shared interface; confirm runtime implementation against it rather
than treating markdown as the actual native Runs prompt.

## Execution lanes
Track A — typed Evidence Bundle, approved strategy knowledge pack, status/event
routing, constrained response schema, semantic/evidence validation and product
quality evaluation. Extend existing EventAdvisoryV2 and MarketReviewV1 rather
than duplicating their source/verification infrastructure.
Track B — native Runs input assembly, versioned skill injection, persistent job
state, model budget/timeout/reuse, rendering and original-card PATCH for MARKET,
INSPECTION and CANDIDATE, distinct real provider ACK, stale revision and recovery.
Agree shared input/output boundary before concurrent edits.

## Acceptance
- Preserve Core status, numerical authorities and source binding; analyze
  WATCH without promoting execution; no private context in initial public scope.
- Validate five-symbol aggregate and individual scenarios, counterevidence,
  low-value/deduplicated events, invalid/stale/failure, exact source references,
  concise Chinese, and the evaluation rubric. No holdout access.
- Keep callback fast; test durable job transitions, retries bounded by existing
  contract, no duplicate sends, original-card revision and ACK reconciliation.
- Move public chart projection into scoped workspace or equivalent narrow
  writable cache in a coordinated producer/consumer change.
- Complete independent delta QA and real native Hermes-to-original-card
  verification for available genuine scenarios. No synthetic EXECUTABLE promotion.

Initial parameter values are proposals. Tune after real provider timing and
quality observations, without changing trading or research eligibility.
