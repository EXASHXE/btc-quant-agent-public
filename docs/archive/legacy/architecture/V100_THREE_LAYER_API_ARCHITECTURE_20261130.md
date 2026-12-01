> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current layer status is superseded by docs/architecture/V100_THREE_LAYER_API_ARCHITECTURE_20261201.md; retain this file for historical design provenance. Do not use this snapshot to infer current execution state or authorization.

# QUANT v1.0 — Three-layer API and permission architecture

Date: 2026-11-30 UTC+8  
Status: LAYER 1 BOUNDED / LAYER 2 LOCKED / LAYER 3 DISABLED

## 1. Design principle

Keep public market observation, personal account visibility and trade execution as three separate capability layers. Possession of one layer's credentials or authorization must not imply access to another. The architecture supports a personal, local, noncommercial decision-support system; it is not an autonomous trading mandate.

## 2. Three-layer model

| Layer | Name | Intended capability | Current status |
|---|---|---|---|
| 1 | PUBLIC_MARKET | Public market data such as K-lines, ticker, order book, OI, funding, mark price, exchange rules and market structure | Bounded approved scope |
| 2 | PRIVATE_USER_DATA | Separate read-only account API access for positions, entry prices, PnL, fills, orders, stops, fees and funding records | LOCKED / NOT ENABLED |
| 3 | TRADE | Create, amend or cancel orders; open/close positions; set or modify execution-side protection | DISABLED / NO KEY / NO CLIENT / NO ROUTES |

## 3. PUBLIC_MARKET boundary

- Public endpoints only; no personal account key.
- Only the bounded market-data collection scope may be used.
- Public data is not evidence of the Owner's actual holdings, fills, fees, margin or realized PnL.
- External calls require the applicable task authorization and source/rate-limit budget.
- No expansion to additional markets, symbols or sources is implied by this architecture document.

## 4. PRIVATE_USER_DATA boundary

The intended future design uses a separate, dedicated read-only API key and GET-only client. Candidate read domains include positions, entry price, unrealized/realized PnL, historical fills, open orders, stop/target orders, fees and funding.

Current status remains LOCKED / NOT ENABLED. No private API key should be created, loaded, tested or used from this document. Before enablement, a separate Owner decision must define exact endpoints, permissions, secret storage, freshness, retention, exposure limits and failure handling. No non-GET route is allowed in the read-only client.

## 5. TRADE boundary

TRADE remains disabled. No trade API key, execution client, order route or automatic position management is authorized. Any future activation would require a separate explicit Owner decision, exact endpoint and risk scope, independent review and operational controls. A read-only account integration cannot silently grow into a trading capability.

## 6. Data and decision boundaries

- Deterministic Core owns numerical eligibility, after-cost R, stop/target calculations, state transitions and any executable classification.
- Hermes/Agent explanations may summarize and contextualize evidence; they cannot promote WATCH into EXECUTABLE.
- Public market evidence and private account evidence must retain source, timestamp, freshness and provenance.
- Missing or stale data remains UNKNOWN/STALE; do not substitute zero or infer an account state.
- A strategy's research qualification is governed by the machine-readable research registry, not by an API connection.

## 7. Current project invariants

PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled. S9 default-off. HOLDOUT_LOCKED. No external calls, private account reads, orders, strategy promotion or profitability claim is authorized by this document.

[This V100 architecture supersedes the V080 three-layer document for current permission status. The V080 file is retained as historical provenance.]
