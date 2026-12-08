# V6.11 production runtime delta (candidate)

Keep `ui-v6.11-frozen` unchanged. The new production gateway is explicit
default-off and uses separate production action and gateway credentials, the
existing genuine Radar decision journal, shared publication/candidate ACK
ledgers, and a separate private-disabled workspace. The single Hermes consumer
still receives callbacks. Do not promote a Sandbox snapshot or reuse its keys.
The bounded UI reader verifies selected card, publication and adjacent chain
links; it is not a full historical integrity verifier or a research reader.
Full historical audit remains the canonical CoreJournalReader.

## Production configuration and rollout

- Enable the production environment only after independent exact-head review.
  Its required fields are enabled, state, workspace_state, pairing_policy,
  home_chat_id, recipient_open_id, layer2 (enabled false). The production state
  is the live Radar operator state, not the Sandbox source snapshot. Workspace
  and the Sandbox trees must be disjoint. Owner and app identities must match
  the verified destination.
- Existing recurrence approval pins the installed manifest, personal config,
  Feishu config and destination. Use the established bounded release procedure
  to stage all four wheels, verify wheel and installed RECORDs, and update
  those exact pins together. Preserve the existing cadence, scope, budgets,
  expiration, private data boundaries and deterministic baseline.
- For interactive production publishing, the protected personal config
  client05_callback has enabled=true, pairing_policy, audience_open_id and
  enable_v6_terminal=true. The producer and production gateway must load the
  same production action credential. Use separate production gateway key.
  The producer writes the existing ACK ledgers; the gateway verifies them.
- The production ingress requires access to live state, public context/evidence,
  ACK ledgers and its separate workspace; the current Sandbox unit has
  ProtectHome and AF_UNIX-only restrictions. Stage and review a scoped unit
  migration before enabling production; keep Sandbox isolated and keep only
  one Hermes consumer. Never expose unrelated private data or trade credentials.
- HistoryRefresher verifies a single genuine publication outside the callback
  deadline and atomically writes the display projection; sender and callbacks
  use only exact publication/card matches. Missing or stale data is not replaced
  by a different publication. No new venue data acquisition is performed.
- Optional advisory config uses the existing public-only Hermes Runs adapter;
  optional card_update binds the enabled Feishu PATCH config and its SHA-256.
  The existing candidate workspace worker can process and PATCH a verified
  candidate result. Market overview/inspection results are retrieved on a
  subsequent click; app-initiated market-result PATCH is not established.
  The optional live provider and update transports require their real runtime
  dependencies, egress and joined ACK verification. Never treat an inline
  callback as an application PATCH or a model success.

## Acceptance

Run production-route synthetic regressions, existing V6 regression suite,
actual public-market capture timing, candidate native AI/PATCH mock integration,
and exact-head independent QA. Stage the install with rollback; do not claim
live acceptance without a genuine production send/ACK, authenticated callback,
and separate native AI-to-original-card evidence. Keep TRADE disabled, S9 off,
B2 frozen and Holdout locked.
