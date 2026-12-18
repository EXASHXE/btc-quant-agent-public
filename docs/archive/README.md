# Documentation Archive

This archive contains superseded project documents, role definitions, prompts, repository-maintenance records, and dated snapshots retained for historical provenance.

## Authority

- Compact startup status: `docs/project/CURRENT_CONTEXT.md`
- Detailed current status: `docs/project/PROJECT_STATE.md`
- Current queue: `docs/project/ACTIVE_QUEUE.md`
- Operating contract (boundaries, roles, routing & QA): `docs/governance/OPERATING_CONTRACT.md`
- Canonical navigation: `docs/INDEX.md`

The exact pre-V2 active documentation surface, including the two uncommitted 2026-12-08 governance updates, is preserved in `pre-v2-snapshot-20261208/` with a SHA-256 manifest. This snapshot is a rollback/reference copy, not current instructions.

Archived prompts and role files are not current startup instructions. Archived task prompts are not dispatch authority. Historical status, permissions, and model routing are superseded where they conflict with canonical documents.

## Preservation and publication

- Legacy files were moved from their former locations; the committed pre-refactor source remains available in Git history at parent commit `899f6640f41390b4757717448685206e93ce5ce7`.
- Legacy Markdown is a derived archival edition: headers, translations, link repairs and redactions change bytes; host and runtime identifiers may be omitted. Original uncommitted versions remain in the untouched source worktree, not necessarily in the parent commit. Historical quotations are translations where applicable; never use these derivatives as sealed evidence.
- Raw QA receipts, host logs, grant files, and sealed execution evidence remain in the Owner-controlled private evidence store. They are referenced by receipt ID and digest in `docs/project/DECISION_LOG.md`; they are not copied into this public repository.
- Local-only research drafts and preregistration working files were intentionally excluded from this public documentation branch. The original local worktree was left untouched.

## Archive layout

- `legacy/project/`, `legacy/architecture/`, `legacy/roles/`: superseded project and technical documents.
- `legacy/docs-prompts/`, `legacy/root-prompts/`: historical role bootstraps and task prompts.
- `legacy/ci/`, `legacy/infrastructure/`, `legacy/repository-maintenance/`, `legacy/historical-engineering/`: historical operational and repository records.
- `receipts/`: public-safe receipt index and evidence-retention policy; raw evidence is private.
- `pre-v2-snapshot-20261208/`: exact pre-refactor active documentation and validator snapshot with SHA-256 manifest.

Machine-readable cross-language golden fixtures may retain localized literal payloads as immutable test data. They are not prose documents; do not translate or normalize fixture bytes.

## Excluded raw audit copies

Four historical repository-maintenance JSON files contain host-specific paths. Their copies are omitted from this candidate; originals remain in the source worktree and parent history where tracked. This is not historical Git redaction.

| File | Original SHA-256 |
|---|---|
| FAILED_ATTEMPTS.json | 5f744d25a0e21cb0df68b3b8fa2bcdcdffb74a27fab3835fbb9b936a0d68ba25 |
| BATCH_RECEIPTS.json | 46fb22f80d0ff4e40d6b4e68bb6e831d22215992d9944119c173167ec7dc4652 |
| SUMMARY.json | 802a710eca915db5912347e87efd6e35eb7915b5255b09f0e9042ea688b942d8 |
| BACKUP_PROOF.json | aaa0887899ead35eebddf984c42738c6bd90044f25a377b75ead74a7fed46067 |

Archive link audit: relative references are validated across canonical active and historical archive Markdown. The exact pre-V2 snapshot retains original relative references and is SHA-256-verified rather than link-rebased. References to the four omitted raw audit copies point to their digest register. Historical external URLs are not live-verified.

## Research 2.1 transition — 2026-12-13

Exact prior active documentation (including V1.3 FULL, Charter, registry narrative and queue) remains available in immutable Git history at `f5f79dfd984e88fb3035360c9da31e4480639e02` and a sealed private snapshot. No old raw files were republished. Historical research records and intermediate task plans are no longer default context. The original sealed R2.1 source stays in private evidence; the active public blueprint is a sanitized English derivative with its source digest.

Only retired-target hyperlinks in derived legacy editions were redirected to the exact prior Git commit; original bytes remain in the preserved snapshot. No sealed research evidence changed.

## Research 2.2 transition & stale-context cleanup — 2026-12-14

Superseded `STRATEGY_RESEARCH_2_1_BLUEPRINT.md` was archived with the standard banner under `docs/archive/legacy/project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md`. The full pre-cleanup active documentation snapshot (including historical pre-R5 `PROJECT_STATE.md` and dated RC3–v1.5 `MODULE_CATALOG.md` overlays) remains preserved verbatim in immutable Git history at commit `67eb5606a67cd0aba0d0de5b24e0bc297eb5ec46`. Sealed Astra Research 2.2 V1.0 (`46cd9221...`) and V1.1 (`ccebd101...`) originals stay in private evidence; `docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md` is the sanitized English controlling baseline.

## V2.1 role consolidation, docs slimming & Feishu retirement — 2026-12-17

Retired `SOL_WEB.md`, `SOL_WEB_RESEARCH.md`, `docs/prompts/tasks/active/README.md`, the three split governance files (`AUTHORITY_AND_BOUNDARIES.md`, `ROLE_AND_DELIVERABLE_CONTRACT.md`, `MODEL_AND_RESOURCE_ROUTING.md`), `MODULE_CATALOG.md`, `RUNTIME_DATA_CONSOLIDATION.md`, `HERMES_INTEGRATION.md`, `TRADE_EXECUTION_CONTRACT.md`, and `STRATEGY_RUNTIME_AND_RESEARCH.md` under `docs/archive/legacy/` with rebased links. Consolidated active governance into `docs/governance/OPERATING_CONTRACT.md`, added `docs/prompts/bootstrap/ASTRA_LOCAL.md`, folded runtime/module/research boundaries into `docs/architecture/SYSTEM_OVERVIEW.md`, and removed all follow-on Feishu card workstreams. Full pre-slimming snapshot remains preserved in Git history at `021016c`.

## R2.2 Post-W2 Context & Evidence Consolidation — 2026-12-18

Consolidated canonical documentation into a 4-tier minimal-context loading path (`AGENTS.md`, `INDEX.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, `PROJECT_STATE.md`, `S2_HYBRID_ML_PLAN.md`, `STRATEGY_RESEARCH_2_2_BLUEPRINT.md`, `RESEARCH_REGISTRY.md`, `PRODUCT_ROADMAP.md`, and `OPERATING_CONTRACT.md`), preserving all 19 canonical files and immutable `DECISION_LOG.md`. Pre-consolidation active docs remain preserved verbatim in Git history at commit `4b99cfb`. Losslessly moved 9 verified zero-reference superseded R2.2 intermediate staging directories from the local private evidence store into `archive/evidence/r22-intermediates-20261218/` with `ARCHIVE_MANIFEST.json`, keeping all raw experiment data, QA receipts, reproducible assets, research identities, and trial ledgers intact.
