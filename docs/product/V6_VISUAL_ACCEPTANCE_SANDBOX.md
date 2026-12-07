# QUANT V6 Visual Acceptance Sandbox

An independent QA worktree. This is not a deployed Feishu application or a
replacement for provider delivery and callback acceptance.

## Run locally
From this worktree:
```sh
python3 tests/qa/build_v6_visual_sandbox.py --out-dir /path/to/new-run
python3 tests/qa/verify_v6_browser.py --evidence-dir /path/to/new-run --engine cdp
python3 -m pytest -q tests/qa/test_v6_visual_sandbox.py
```

The six preview JSON files preserve the exact native render output. All samples
remain synthetic and NON_SENDABLE by the production sender. The builder fails
closed on active controls or routing fields. No production app, recipient,
signing key, account data, or runtime configuration is used.

## Real Feishu visual preview
Use the official Feishu Card Builder, signed into the intended test user.
Create a Card JSON 2.0 card and import/paste one JSON at a time if supported.
Use Send Me a Preview, at most six times per approved run. The developer
assistant sends a preview to the logged-in user. Record actual mobile results
in a separate receipt; do not edit the generated acceptance manifest to imply
a provider ACK. Unsupported imports or schema errors are findings.

Official guide:
https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/feishu-card-cardkit/feishu-cardkit-overview

Inspect first screen, icons, color, chart, spacing and collapsible panels.
Disabled controls are intentional: preview cannot establish callback or PATCH
acceptance. Never send these files through the production sender.

## Dedicated app phase (not provisioned)
Owner creates a distinct enterprise self-built test app, enables bot capability,
limits visibility to test personnel, and authorizes message sending and card
action callbacks. Use official SDK long-connection callback mode if supported.
Use newly issued app credentials kept locally by the Owner, not production
credentials. Build an isolated test-only callback binding, destination allowlist,
fixture store and six-message budget before enabling live sends. Verify original
message update and provider receipt; retain no secrets in evidence.
No production Hermes changes are necessary.
