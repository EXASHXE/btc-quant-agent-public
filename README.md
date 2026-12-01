# QUANT v1.0-rc1 candidate

QUANT is a local decision-support tool for Binance USDⓈ-M public market data. It uses completed candles and the frozen B2 V1 strategy to produce advisory market cards for a 2–12 hour horizon. Account context is unavailable. The candidate has no Layer 2 account-access or Layer 3 trade-execution client.

| Distribution | Purpose | CLI |
| --- | --- | --- |
| `quant-transport` | Allowlisted public GETs, TLS verification, timing and request budgets | |
| `quant-core` | Causal market admission, frozen B2 V1 decisions and the local journal | `quant` |
| `quant-agent-bridge` | Journal queries, card rendering, Hermes assets and Feishu delivery safeguards | `quant-bridge` |
| `quant-research` | Point-in-time research, B2 diagnostics and preserved Stage 2 replay tooling | `quant-research` |

The [candidate guide](docs/STAGE3_RC1_CANDIDATE.md) covers offline installation, regression testing, local replay and rollback. The [research guide](packages/quant_research/README.md) describes the research data and sealed holdout boundaries.

This branch is for independent Controller review. Operator activation and release tagging require separate authorization.
