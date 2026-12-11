# QUANT V6 unified Feishu ingress

U1 is an offline candidate for the shared Azrael app. Hermes owns the app connection and the single `card.action.trigger` registration. The legacy standalone relay remains disabled. Production has no endpoint, credentials or state in this candidate.

## Callback and compatibility

Hermes first checks the SDK action for reserved fields. The reservation covers the V6 `card_format` and `action_id` keys, the `surface` and `snapshot` pair, and QUANT-prefixed keys or action names/tags. These signals reserve the callback even if their values are invalid or the endpoint is unavailable. The existing Hermes dispatcher continues handling ordinary messages, reactions, approvals, update prompts, clarify choices, pickers and generic card commands.

The pinned SDK exposes a dispatcher registration for card callbacks. Its WebSocket client drops CARD frames before it can invoke that registration. The SDK patch dispatches an assembled CARD frame through the existing EVENT dispatcher and response serialization. It leaves the Hermes WebSocket wrapper and SDK connection, reconnect, ping, thread and loop behavior intact. The Hermes patch adds one branch to the existing card callback and uses the same SDK response class as Hermes. Hashes and patch filenames are in [unified-source-pins.json](patches/unified-source-pins.json).

The stdlib-only IPC module is staged beside the Hermes adapter and shared with the QUANT package. A configured WebSocket callback forwards a projected version of the SDK event through a Linux Unix `SOCK_SEQPACKET` socket. The projected body contains the app and event identity/time, operator open ID, original chat and message IDs, the action value and an optional select option. It omits provider tokens, credentials and other operator identifiers. The private runtime directory and socket use modes 0700 and 0600. Both peers verify `SO_PEERCRED` against their effective UID. The template uses the same root service UID as Hermes. That UID is the local trust boundary. Access by root is equivalent to access by the trusted service.

One request packet contains an unsigned, big-endian 64-bit monotonic deadline in nanoseconds followed by at most 16 KiB of UTF-8 JSON. One response packet carries at most 128 KiB of native callback JSON. Both ends use the same monotonic clock. The client has 1.5 seconds for the complete local exchange. The server checks the deadline before routing, handles one connection at a time with a backlog of four, and drops replies that miss the deadline. A callback already admitted may finish after the caller times out. The handler does not retry and uses the provider event ID for replay suppression and the existing action ID for mutation idempotency.

The local peer gate precedes strict envelope validation. The existing `FeishuEnvironmentRouter` creates the environment-specific signed gateway envelope from that validated payload. The existing `EnvironmentFeishuGatewayIngress` checks the signature, event time, sandbox app, configured chat and paired owner. It checks the action HMAC before admitting replay state. Summary-family clicks require a sandbox delivery acknowledgment for the original message and recipient. Candidate clicks require the matching current, acknowledged candidate and revision in the sandbox update ledger. Those anchor checks use the existing Client05 predicates. Backend invocations, application-initiated updates and trade routes are disabled in the sandbox builder. The service template restricts sockets to AF_UNIX and denies IP access.

Success is a native inline `card` or `toast` response to the Feishu click. Failures return a short error toast when the callback can still respond. Server logs use fixed outcome strings. Keep SDK logging at INFO or higher because the pinned SDK's DEBUG mode includes decoded provider frames. An inline card result does not establish an application-initiated PATCH or joined Hermes AI trace.

## One-shot Sandbox Advisory V3 canary

The optional `--sandbox-canary-config` takes a protected, Sandbox-only
`QUANT_FEISHU_UNIFIED_INGRESS_V1` config with `production` set to
`{"enabled": false}`. Its app, paired recipient, chat and writable Sandbox state
must match the active ingress's Sandbox binding. Its market source is a
separately staged read-only snapshot. Use `stage_sandbox_market_snapshot.py
--manifest-source` to carry over the exact matching READY manifest from Radar.
The sender requires the pinned manifest, 4h tick and a publication less than
4 minutes old. The click, model result and PATCH must fit the same window.

In the Sandbox environment object, enable `advisory` with the unique
`inspection_id`, `tick_ms`, `manifest_sha256`, approved provider and model, and
the pinned Skill directory. Enable `card_update` with the SHA-256 of the
protected sibling `sandbox-canary-feishu.json`. The credential must bind the
same Feishu app and chat, the official Feishu HTTPS endpoint and native card
update permission. Use the existing Sandbox signing credentials. Keep Layer 2
off and explicitly set `TRADE_MODE=DISABLED`.

Use `send_sandbox_overview.py --config <canary-config> --inspection-id <id>
--send` with the Sandbox credentials directory. The sender verifies the
active Sandbox binding in the sibling `ingress.json`. The existing SDK consumer
admits the owner's **AI 速评** click only on the original Provider-ACKed message
at revision 1. Ingress durably queues the job. A separate invocation with
`--sandbox-canary-worker`, the existing ingress config and the same canary
config processes admitted work with the Sandbox credentials and approved
host egress. The shared ingress retains its existing network restrictions.

Reconcile the send row in `bridge_summary_deliveries.sqlite` with the review
worker's request, original-message anchor, revision 2 and Provider ACK receipt.
The receipt records Feishu's HTTP status and result code, the SHA-256 of the
PATCH request and the digest of the decoded provider response. A repeat of the
same sender invocation resolves the original send receipt. An ambiguous PATCH
requires independent provider reconciliation.

## Offline pairing

`SandboxPairing` is the U1 offline challenge implementation. It requires a trusted operator to verify the exact Azrael app, owner's app-scoped open ID and P2P chat before generating the challenge. The pinned SDK does not carry chat type in a card callback, so a callback cannot certify that a chat is P2P. The challenge is valid for up to 120 seconds and must be bound to the provider-acknowledged challenge message before it can be consumed. Consumption checks the same app, chat, operator, message and nonce and returns the verified operator once. The in-memory challenge expires on process exit. The U1 service has no pairing route and never writes a pair record from a callback. U2 must arrange authorized out-of-band P2P verification, a challenge delivery and capture of the authenticated click, then stage the protected sandbox owner record explicitly. A normal business callback does not participate in pairing.

## U2 activation sequence for separate Owner authorization

1. Obtain independent QA and the exact U2 grant. Confirm the current Hermes PID, launcher, source and leased SDK generation still match the pins. Verify the sole Azrael consumer, WebSocket callback configuration, intended P2P chat and approved owner. Resolve any source or runtime drift before staging.
2. Stage hash-verified copies of the Feishu plugin directory with the adapter patch and shared IPC file, and of the SDK `lark_oapi/ws` directory with the SDK patch. Exclude bytecode from both staging trees. For host activation, use read-only directory bind mounts in the Hermes unit's own mount namespace targeting the existing canonical Feishu plugin and leased SDK WS directories. The pinned launcher places the canonical checkout and leased generation first, so setting `PYTHONPATH` in a drop-in alone will not install the overlay. Verify the mounted source and target hashes in the authorized namespace before provider testing.
3. The Sandbox unit selects `run_feishu_gateway.py --profile sandbox --transport ipc`. Stage the local service from [the unit template](quant-feishu-unified-ingress.service.in) and [the disabled config template](unified.example.json). Provide two separate Sandbox HMAC credentials via systemd and supply only the approved non-secret app ID, verified owner and P2P chat. Prepare isolated writable Sandbox state and the approved read-only market snapshot. Provisioning and operation of the challenge channel require the U2 grant. Keep Production absent or explicitly disabled and keep the standalone relay disabled.
4. After explicit authorization to enable Sandbox, set the local config gates and start the local Unix handler. The Hermes unit drop-in can then set `QUANT_FEISHU_UNIFIED_SOCKET=/run/quant-feishu-unified/callback.sock`. Perform any required Hermes restart as a separately authorized step and verify one WebSocket consumer. Test preserved Hermes message, reaction, approval and choice behavior as well as the real authorized Sandbox click, replay rejection, native response on the original message, and end-to-end response deadline. Record receipt for callback and inline result. A provider-acknowledged application PATCH requires its own exact authorization, transport and joined receipts.
5. Under U2 rollback authority, first close Sandbox by disabling the config or removing the socket route. Stop only the new local unit, remove its Hermes socket environment and read-only mounts, then restore the prior Hermes service configuration under the approved restart procedure. Verify the original source hashes, connection ownership, disabled standalone and Sandbox/Production routes, and preserve evidence. Remove or revoke only U2-provisioned sandbox state and credentials according to the grant.

U1 rollback consists of discarding the candidate changes or the isolated worktree and retaining the sealed evidence. U1 applies no service operations or live pairing.
