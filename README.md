# QUANT v1.0 — Engineering Documentation

Personal, local, noncommercial quantitative decision support. This repository documents the RC3 architecture, current project state, governance, research qualification, and role handoffs. It is not an execution grant or a profitability claim.

## Start here

- [Canonical documentation index](docs/INDEX.md)
- [Current project state](docs/project/PROJECT_STATE.md)
- [Active task queue](docs/project/ACTIVE_QUEUE.md)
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

**Current boundary:** RC3 remains the frozen v1.0 baseline; M2 is installed-stopped and M3 startup is accepted only within its bounded scope, with in-process runtime still unverified. Wave 3 was closed for progression by the Owner's 2026-12-01 waiver; LB-06/LB-07 were waived, not independently passed. Wave I Package I-1 is running as isolated v1.1 offline development. The Owner has approved private temporary scratch for synthetic tests only; the affected suites subsequently passed 139/139. Full offline validation in editable and wheel-install modes is still running; the partial editable-mode log has surfaced failures, so final totals and diagnosis remain pending. PRIVATE_USER_DATA remains locked; TRADE, S9, Proactive AI and Holdout remain disabled/locked; no production startup, Gate C, or live external activity is authorized.
