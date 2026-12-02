# QUANT v1.0 — Engineering Documentation

Personal, local, noncommercial quantitative decision support. This repository documents the frozen RC3 rollback reference, consolidated v1.2 release candidate, v1.3 development architecture, project state, governance, research qualification and role handoffs. It is not an execution grant or profitability claim.

## Start here

- [Canonical documentation index](docs/INDEX.md)
- [Current project state](docs/project/PROJECT_STATE.md)
- [Active task queue](docs/project/ACTIVE_QUEUE.md)
- [Owner product roadmap V2.1](docs/project/PRODUCT_ROADMAP.md)
- [Module catalog and goal audit](docs/project/MODULE_CATALOG.md)
- [Decision and evidence ledger](docs/project/DECISION_LOG.md)

## Architecture and governance

- [System overview](docs/architecture/SYSTEM_OVERVIEW.md)
- [Hermes integration](docs/architecture/HERMES_INTEGRATION.md)
- [Strategy runtime and research](docs/architecture/STRATEGY_RUNTIME_AND_RESEARCH.md)
- [Authority and boundaries](docs/governance/AUTHORITY_AND_BOUNDARIES.md)
- [Role and deliverable contract](docs/governance/ROLE_AND_DELIVERABLE_CONTRACT.md)
- [Model and resource routing](docs/governance/MODEL_AND_RESOURCE_ROUTING.md)

## New conversation entry points

- [Sol WEB bootstrap](docs/prompts/bootstrap/SOL_WEB.md)
- [Neon WEB bootstrap](docs/prompts/bootstrap/NEON_WEB.md)
- [Engineering Worker bootstrap](docs/prompts/bootstrap/ENGINEERING_WORKER.md)

Current state is owned by PROJECT_STATE.md; the task queue is owned by ACTIVE_QUEUE.md. Historical documents are in [the archive](docs/archive/README.md). Full QA receipts and host evidence remain private and are referenced by ID and digest only.

**Current checkpoint (2026-12-02 18:46 UTC+08:00).** v1.2 consolidated a26b1b71 and installed-stopped for daily-use services; four packages 1.1.0.dev0, Hermes gateway running. v1.3 Track 1 Router V2 accepted offline, Track 2/3 R2 awaiting Sol QA. SCI-01 report-only authorized; Wave 2 and live preflight/G3 gated. TRADE=DISABLED, HOLDOUT=LOCKED, S9=DEFAULT_OFF. See [Project State](docs/project/PROJECT_STATE.md) and [Active Queue](docs/project/ACTIVE_QUEUE.md).
