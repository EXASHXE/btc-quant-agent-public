> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Three-Layer API and Permission Architecture

Revision: 2026-12-01
Status: LAYER1_BOUNDED / LAYER2_LOCKED / LAYER3_DISABLED / GATEWAY_STATE_DRIFT_UNRESOLVED

Current operational state is controlled by the [V100 Active Checkpoint](../project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md).

## 1. Architecture

~~~mermaid
flowchart TD
  P[Layer 1: PUBLIC_MARKET] --> C[quant_transport + quant_core]
  C --> B[quant_agent_bridge / Hermes]
  A[Layer 2: PRIVATE_USER_DATA, read-only] -. locked .-> O[Account overlay]
  B --> U[Human decision support]
  T[Layer 3: TRADE] -. disabled .-> X[No order execution path]
~~~

## 2. Layer 1 — PUBLIC_MARKET

Bounded public market data only:
- Klines, ticker, order book and permitted public derivatives context.
- Binance USD-M public endpoints through exact route allowlists and transport budgets.
- BTCUSDT, ETHUSDT and SOLUSDT.
- Intended analysis stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

Implementation:
- quant_transport handles bounded HTTP/TLS, exact routes, request budgets and venue clock.
- quant_core handles normalization, causal admission, deterministic B2 decisions, market context and Radar snapshots.
- Existing S3 Plan A genuine public scan evidence recorded 39/39 HTTP 200 with zero retries.

Limitations:
- PUBLIC_MARKET remains bounded.
- Gate B formal field acceptance is not complete.
- M2 installed-stopped acceptance does not prove the post-M2 production service path.
- No additional public API scope is authorized by this document.

## 3. Layer 2 — PRIVATE_USER_DATA

Designed future read-only layer using a separate read-only API key and explicit data scope:
- positions and entry prices;
- realized/unrealized PnL;
- fills and close history;
- stop-loss/take-profit and open orders;
- fees and funding.

Current implementation state:
- account_model, account_overlay, account_store and synthetic_fixtures exist in quant_agent_bridge.
- The account overlay can be tested with synthetic snapshots and local data contracts.
- No live private API integration is enabled.
- PRIVATE_USER_DATA remains LOCKED.
- No key, account read, private request or real portfolio exposure is authorized.

## 4. Layer 3 — TRADE

Disabled:
- no live order placement;
- no automatic open/close;
- no automatic stop/take-profit management;
- no trade key or current trade execution route;
- no autonomous trading.

The project remains decision support, not an automated execution bot.

## 5. Cross-layer controls

- Public transport cannot silently inherit private-account or trade credentials.
- Private account reads must use an independent read-only credential and separately reviewed scope.
- Trade execution must remain physically and logically separate from both data layers.
- Human approval is not a substitute for least-privilege API scope.
- No layer is enabled by package presence, test pass or documentation update.

## 6. Current deployment state

RC3 was installed by M2 and independently accepted by Sol in the stopped state at the QA timestamp. A later read-only observation found hermes-gateway.service active/running with start origin unknown and no M3 authorization found. Production runtime remains NOT_VERIFIED; see [Unexpected Gateway Startup Drift](../project/V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md). Gate B/C remain unauthorized. No API layer is enabled by this observation.
