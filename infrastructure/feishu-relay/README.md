# QUANT Feishu Dual-Environment Callback Relay

## Architecture decision

Use one Feishu app identity (the existing Azrael app) and exactly one long-connection consumer. Do not start independent sandbox and production WebSocket consumers for the same app: Feishu can distribute callbacks across connected instances, which would break environment affinity.

The single consumer routes each card.action.trigger by the quant_environment field embedded in the button value. The field is covered by the per-environment review_action_id HMAC. A changed marker therefore routes to the other gateway but fails that gateway's action signature. Missing/unknown markers are rejected; there is no implicit production fallback.

    Azrael app (one app_id/app_secret)
             |
             | outbound Feishu long connection; no public inbound listener
             v
    Single patched Lark SDK consumer
             |
             | parse quant_environment; generate internal gateway HMAC
             +-------------------------+
             |                         |
        sandbox gateway           production gateway
        own action key            own action key
        own state/nonce DB        own state/nonce DB
        own pairing policy        own pairing policy
        own callback ledger       own callback ledger
        production disabled       production disabled

The shared Azrael app_id/app_secret is a transport identity, not an environment signing key. Sandbox and production HMAC keys, pairing policies, SQLite stores, approval records, and environment markers are separate.

## Security properties

- Outbound WebSocket only; no public HTTP callback URL, TLS listener, firewall opening, or Cloudflare Tunnel reuse. The relay explicitly unsets proxy environment variables because the Feishu long-connection SDK path is configured for direct outbound access.
- Feishu requires the callback response within 3 seconds. The relay returns a synchronous response and logs only a coarse slow-callback duration warning at 2 seconds; it never logs event bodies or user IDs.
- Exactly one process lock per Azrael app.
- Only card.action.trigger is registered. No free-form message command handler.
- quant_environment is mandatory at the relay and included in the button action HMAC.
- Gateway and action HMAC keys are distinct and environment-specific.
- Owner chat ID and owner open_id are explicit configuration; the sender allowlist is root-owned mode 0600.
- Nonce replay protection and existing gateway origin checks remain active.
- Sandbox reads only public market cards/context from the production market store through a read-only facade. All watchlist, journal, review, incident, nonce and other writes go to sandbox state.
- Sandbox account cache is empty by default. Risk Center must show unavailable rather than read production account/position data.
- Hermes AI, Native Card PATCH, Guardian lifecycle writes, unified callbacks and TRADE remain disabled.
- Production remains disabled until a separate production approval and QA. Production keys are not created by this package.

## Lark SDK compatibility

The pinned sandbox runtime uses lark-oapi==1.7.5. That release returns early for WebSocket CARD frames, so card.action.trigger callbacks are dropped. Upstream PR #177 proposes routing CARD through the same dispatcher/response path as EVENT; it was open and unmerged at the time of this review.

apply_sdk_patch.py applies only that one-line dispatch fix inside the isolated sandbox virtual environment. It refuses other SDK versions or unexpected source shapes. tests/test_sdk_card_frame.py verifies both EVENT and CARD frame dispatch plus response serialization. Do not patch the production venv.

## Environment paths

| Resource | Sandbox | Production (future) |
|---|---|---|
| State | /root/.quant-v6-sandbox/state | /root/.quant-v080 |
| Pairing policy | /root/.quant-v6-sandbox/config/owner-paired-senders.json | /etc/quant-feishu-relay/owner-paired-senders.json |
| Gateway key | sandbox-only credential | separate production credential |
| Action key | sandbox-only credential | separate production credential |
| Runtime | /root/.quant-v6-sandbox/venv | separately reviewed production runtime |
| Enablement | explicit temporary gate | separate Owner approval |

relay.example.json is a template. The installed sandbox config is kept outside the repository and defaults disabled. The service template is not installed or started by this package.

## Activation sequence

1. Confirm Azrael is a Feishu custom app that supports persistent connection mode.
2. In the Feishu developer console, configure the app to use persistent connection mode and subscribe only to card.action.trigger for this relay. Publish the app configuration if Feishu requires it. Do not change unrelated scopes or callbacks.
3. Obtain the owner's Feishu open_id and confirm the existing destination is a one-to-one owner chat. Populate the sandbox pairing policy and recipient.
4. Install the isolated wheel set and patched SDK into /root/.quant-v6-sandbox/venv; copy the relay code to /opt/quant-feishu-relay.
5. Verify config digests, credentials, file modes, state separation, and single-consumer lock. Only then set sandbox enablement and start the temporary service.
6. Send one clearly labelled sandbox V6 overview card with signed quant_environment=sandbox buttons. Test opportunity center, filters, detail, track/undo, journal, risk read-only and MTF.
7. Stop the temporary service, verify it is inactive, revoke/delete sandbox keys and owner pairing, disable sandbox config, and verify production main/config/state are unchanged.

## Production migration

Do not copy sandbox secrets or state. A later production rollout creates fresh production gateway/action keys, a production pairing policy, production state and a production runtime. It then enables the production route only after separate QA. The same single long-connection process dispatches both environments; never start a second Azrael consumer.


## Hermes-owned ingress candidate

For the default-off U1 design, patch staging, and later activation and rollback, see
[QUANT V6 unified Feishu ingress](UNIFIED_INGRESS.md).
