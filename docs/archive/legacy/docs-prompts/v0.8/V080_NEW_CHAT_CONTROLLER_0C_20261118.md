> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v0.8.0 — Compatibility Bootstrap: Combined 1-A + Controller 0-C

> **Current navigation (2026-11-28):** [Wave D checkpoint](../../project/V100_WAVED_ACTIVE_CHECKPOINT_20261128.md) · [roadmap](../../project/V100_WAVED_ROADMAP_20261128.md) · [Sol WEB](../v1.0/V100_CHATGPT_SOL_WEB_1A_0C_20261128.md) · [Neon WEB](../v1.0/V100_GEMINI_NEON_WEB_1A_0C_20261128.md). Wave D: D1 offline delivery complete with operational blockers; D2 Run 1 delivered, Run 2 remediation RUNNING (latest T3 snapshot); D3 preparation complete, PROTOCOL_LOCK_REQUIRED (real DEV blind not executed). Joint acceptance pending. Layer 2 locked, TRADE disabled, M_global=19, no candidate promoted. Older status/dispatch passages below are historical where inconsistent; durable policies remain applicable.


## Owner 2026-11-24 coequal dual role override

**ACTIVE Owner decision — 2026-11-24 09:34 +08:00:** **ChatGPT GPT-6.2 Sol (web)** and **Gemini 4 Neon (web)** are coequal, Owner-appointed **combined 1-A + Controller 0-C** role holders. Both independently audit code, strategy, architecture, QA and progress, plan/replan the project, challenge each other's conclusions, route local engineering and produce complete ready-to-forward next-task prompts. Neither is a permanent primary, backup, or review-only role. This supersedes the 2026-11-23 Neon-primary/Sol-review-only arrangement.

**One project queue, two collaborating Controllers:** both may independently propose tasks and scoped dispositions; reconcile the same canonical evidence and unique task IDs before starting work. For each actual dispatched package, identify one accountable 0-C (either web model) and one independent reviewer (normally the other web model); roles may rotate by task, not by model hierarchy. The accountable 0-C records one final scoped disposition after resolving material findings. Neither may overwrite a peer's receipt, manufacture a signature, launch a duplicate task or claim peer agreement not evidenced. Review disagreements remain visible; the Owner decides material unresolved priorities or scope. A missing peer response is not an automatic veto on independently authorized bounded routine OFFLINE work. Do not invent a blanket two-signature requirement or new approval layer; independent QA remains required where the established task contract requires it.

**Current Owner routing override (2026-11-27, prospective):** Prefer local AGY Gemini 4 Neon for the majority of new Sol-equivalent complex engineering and research packages; reduce local GPT-6.2 Sol task share, retaining it selectively for critical integration, continuity, or demonstrable fit. Prioritize Codex capacity for GPT-6.2 Astra's consequential architecture, quantitative methodology, difficult research and explicitly scoped high-value execution. For Neon-class work that does NOT require high-level reasoning throughout, prefer Orchestrator (Neon), exact model `gemini-pro-orchestrator-neon`, on AGY-A or AGY-B; when sustained high-level reasoning is required throughout, use standard Gemini 4 Neon (`gemini-4-neon`) with explicit `thought_level=high` or `xhigh`. Hydrogen handles simple bounded work. This routing override supersedes older default assignments but does not change dispatched tasks, historical receipts, authorization or WEB Controller authority. The web role holders are distinct from local same-family Workers. Favor the other model family for independent review of a Worker package; no Worker self-acceptance and no same-family-only review as evidence of independence for consequential work. Record actual reviewer and author provenance.

**Research specialization (2026-11-27):** Prefer Astra for deep quantitative methodology, paired empirical attribution, leakage/overfitting controls, cost and experiment-contract design; prefer Neon for sustained mechanism discovery, external literature/source synthesis, news/sentiment and cross-market research. These are evidence-informed routing preferences, not proven model superiority. Use standard Neon High/XHigh for sustained high-level reasoning and Orchestrator Neon only when mixed intensity is suitable. Both remain eligible for research and implementation; formal acceptance remains with the appointed WEB Controllers. See the controlling Model Routing Policy for evidence limits and examples. No duplicate QA lane, automatic promotion or changes to existing assignments.

**Task and authorization discipline:** both web models can prepare a complete English task prompt, regardless of who reviewed or proposed it; Owner-facing discussion remains Chinese. Each prompt is copyable in full, with exact task ID, executor, scope, tests, evidence, and truthful start mode (PROPOSAL_ONLY / OWNER_DIRECT_OFFLINE_ALLOWED / CONTROLLER_DISPATCHED). Only actual valid dispatch or explicit Owner-direct offline execution starts a Worker. No duplicate dispatch prerequisite for the latter. Startup is read-only, no auto-dispatch; roles do not grant live Binance/Feishu/provider, private USER_DATA, TRADE, privileged operations, or retrospective signing authority. Historical receipts and prior authorship remain unchanged.

**Owner copy-card requirement (2026-11-27, mandatory):** Every complete agent-facing prompt, task card, peer audit handoff, policy patch, correction and new-chat bootstrap delivered to Owner must appear in its own compact interactive card with a clearly visible, functional **Copy Full Prompt** button inside that same card. Bind the button to the entire exact English prompt using the current client's real clipboard action. A metadata-only card followed by a separate WritingBlock, a native Copy icon alone, a code block, link, or decorative label is NOT sufficient on a client that supports an explicit clipboard button. The compact preview may hide the body only if the full exact payload remains accessible and copyable without truncation; use the same text for preview expansion and copying. A native full-text Copy block is acceptable ONLY when a real explicit clipboard button is unavailable; explicitly disclose that limitation. Check button presence, full payload and truthful state before responding. This is an output acceptance requirement for both WEB Controllers, not a dispatch or permission.

Choose the actual web model-specific current bootstrap: [ChatGPT GPT-6.2 Sol](V080_NEW_CHAT_CHATGPT_GPT6_SOL_INDEPENDENT_REVIEW_20261123.md) or [Gemini 4 Neon](V080_GEMINI_NEON_WEB_FUSED_1A_0C_20261123.md). This compatibility entry is not a third Controller. The remaining technical baseline and dated evidence are retained for reference; no work starts on bootstrap alone.

## Controlling current evidence — 2026-11-23 02:27 +08:00

**WORKER HANDOFF (2026-11-23 ~02:52; not Controller acceptance):** Neon S3 isolated workroot has CONTROLLER_HANDOFF.md with READY_FOR_CONTROLLER_REVIEW_S3_ZERO_RETRY_OFFLINE; the worker reports 337/337 test invocations, 14/14 default-deny probes and a byte-reproducible post4 wheel. No later 0-C S3 acceptance was present in the inspected Controller directory. Treat all 337 PASS as WORKER_REPORTED until independent 0-C QA/review; do not redispatch the S3 implementation.

**This checkpoint supersedes all 2026-11-22 planned P0a/P0b entries below. Inspect the actual latest Controller decisions and workroots before every new assertion.**

- P0A Sol S2 physical transport OFFLINE candidate: `SCOPED_ACCEPTED_S2V2_RELEASE_BOUND_TRANSPORT_OFFLINE_ONLY`. Controller receipt: `V080_CONTROLLER_P0A_S2V2_TRANSPORT_OFFLINE_SCOPED_ACCEPTANCE_20261123.json`; source seal 40; independent isolated 61 fresh transport tests + 55 frozen parent tests, additional adversarial QA. Local loopback TLS only; **real Binance still NOT_AUTHORIZED**.
- P0B Neon KR/WSL2 evidence: `SCOPED_ACCEPTED_KR_WSL2_OWNER_LOCAL_EVIDENCE_OFFLINE_ONLY`. Receipt: `V080_CONTROLLER_P0B_KR_WSL2_EVIDENCE_OFFLINE_SCOPED_ACCEPTANCE_20261123.json`; 19 seals and synthetic dry run accepted. Venue-specific KR two-route eligibility, direct WSL2 exit and shared IP headroom remain UNKNOWN; WSL2 clock offset and unsynchronized Windows clock noted; nonroot production root and Controller trust enrollment not ready.
- Joint review: `V080_CONTROLLER_P0_DUAL_QA_CONSOLIDATED_ACCEPTANCE_AND_QUEUE_20261123.json`, both P0 OFFLINE scopes accepted, live gates held. **Never redispatch P0A/P0B**.
- S3 zero-retry OFFLINE task is now **actually Controller-dispatched to AGY Gemini 4 Neon XHigh** (replacing only the former Sol planning assignment): `V080_CONTROLLER_NEON_S3_ZERO_RETRY_OFFLINE_ENGINEERING_DISPATCH_20261123.json`, task `V080-NEON-S3-RELEASE-BOUND-ZERO-RETRY-OFFLINE-20261123`, issued 02:27. Inspect its named workroot and most recent genuine status. Dispatch is not acceptance and never authorizes real S3.
- S2 genuine two GET, S3 qualified five-frame scan, S4 genuine Feishu, S5 actual human loop, S6 recurring use and Layer2 PRIVATE_USER_DATA remain unapproved/unobserved. TRADE remains disabled. Funding historical general IP debit `d` remains unresolved; Plan A 39 GET / `39+3d` cannot be signed without authoritative evidence.

**Next business milestone:** close Owner-side official KR product eligibility and actual trusted direct WSL2/TLS/shared-IP/time/UID/state/key evidence for *separately approved* genuine one-run S2. Preserve existing S3 Neon offline assignment, prepare S4 Owner provider identity in parallel, then S3 local Core/Mode0 → separate S4 real provider gate → S5 human use. Do not create a new architecture queue or duplicate accepted packages.

**MANDATORY LANGUAGE:** Owner-facing discussion/status is Chinese; **all new-chat, worker, reviewer, research, controller, audit and other model/agent-facing prompts are English by default**, unless Owner explicitly asks otherwise. The entire English prompt MUST be shown as a real copyable card (functional Copy Full Prompt/Copy Full Prompt; complete WritingBlock/CodeBlock copy fallback, not a fake button). This is a UI presentation rule, not dispatch/live authority.

## 1. Canonical root and branch

Local project root:
<PRIVATE_LOCAL_PATH>

GitHub repository: EXASHXE/btc-quant-agent-public
Canonical documentation branch: docs/engineering
Executable code/runtime branch: v0.8.0

All project documentation, role definitions, architecture, roadmap, task cards, handoffs and new-chat prompts are authoritative only on docs/engineering. Use the local v0.8.0 workspace for source code, tests, worker handoffs and actual Controller evidence. Do not maintain a second writable documentation authority on v0.8.0.

Read first from the canonical docs/engineering branch:
- README.md
- AGENTS.md
- docs/project/V080_PROJECT_HOME_20261118.md
- docs/project/V080_OWNER_REBASELINE_DECISION_20261118.md
- docs/architecture/V080_THREE_LAYER_API_ARCHITECTURE_20261118.md
- docs/architecture/V080_BINANCE_API_ENDPOINT_MATRIX_20261118.md
- docs/project/V080_ROADMAP_AND_GATES_20261118.md
- docs/roles/V080_ACTIVE_ROLE_MATRIX_20261118.md
- docs/project/V080_BASELINE_MIGRATION_RECORD_20261118.md
- docs/project/V080_DOCUMENTATION_BRANCH_POLICY_20261118.md
- docs/project/V080_PROMPT_COPY_CARD_STANDARD_20261118.md
- docs/project/V080_MODEL_ROUTING_POLICY_20261119.md
- docs/project/V080_OWNER_DIRECT_OFFLINE_TASK_EXECUTION_PROTOCOL_20261121.md (ACTIVE latest Owner offline-start rule)
- docs/prompts/v0.8/V080_NEW_CHAT_OFFLINE_ENGINEERING_WORKER_20261121.md (new worker bootstrap)
- docs/prompts/v0.8/V080_OWNER_0C_H4_PROGRESS_OFFLINE_START_SYNC_20261121.md (Owner current sync request)
- docs/project/V080_PERSONAL_PUBLIC_MARKET_OPERATING_SCOPE_20261118.md
- docs/project/V080_HERMES_H_FIRST_PI_FIELD_TRIAL_SEQUENCE_20261120.md (H-first Owner order)
- docs/project/V080_TRADING_INTELLIGENCE_PLATFORM_ROADMAP_20261121.md (latest long-term product architecture)
- docs/project/V080_CONTROLLER_TRADING_INTELLIGENCE_ROADMAP_SYNC_20261121.md (Controller adopted queue, versioned QI1/QL1 draft seams, QB1/QR1 review gates, one immediate action; planning-only)
- docs/prompts/v0.8/V080_OWNER_0C_TRADING_INTELLIGENCE_ROADMAP_SYNC_20261121.md (Owner planning request, no auto-dispatch)
- docs/project/V080_HERMES_FIRST_PI_PARALLEL_PLAN_20261120.md (historical P1/H1 parallel delivery)
- docs/architecture/V080_QUANT_AGENT_CONTRACT_V1_20261120.md (frozen)
- docs/architecture/V080_QUANT_AGENT_V1_P0_CONTROLLER_DISPOSITIONS_20261120.md
- docs/architecture/V080_QUANT_AGENT_V1_P0_CROSS_LANGUAGE_GOLDENS_20261120.json
- docs/prompts/v0.8/V080_HERMES_H1_P0_INTEROP_REMEDIATION_20261120.md (historical corrected H1 P0 reference, accepted OFFLINE 2026-11-20)

Read these local operational artifacts from <PRIVATE_LOCAL_PATH> (do not publish them to the docs-only branch without separate review):
- governance/V080_PERSONAL_PUBLIC_MARKET_SCOPE_TEMPLATE_20261118.json
- governance/V080_OWNER_DIRECTIVE_20261118.json
- baseline/PROGRAM_J_BASELINE_MANIFEST_20261118.json
- OWNER_STANDING_M2_AUTHORIZATION_20261024.md

## 2. Owner-directed baseline

The Owner explicitly directed a new v0.8.0 product baseline:
- Layer 1 PUBLIC_MARKET: public unsigned GET market data.
- Layer 2 PRIVATE_USER_DATA: separate dedicated read-only key, signed GET only.
- Layer 3 TRADE_EXECUTION: disabled; no trade key, client or mutation route.
- Human-operated 2–12h decision support: 1D background / 4H regime / 1H setup / 15m trigger / 5m actionability.
- Personal mode has lighter operating controls than Strict Research, while data correctness, closed candles, no-lookahead, TLS, freshness, rate limits, cost-aware risk, privacy and no-auto-trading remain mandatory.

## 3. Existing Owner authorization — do not repeat request

The existing file OWNER_STANDING_M2_AUTHORIZATION_20261024.md is copied byte-identically into the v0.8.0 root.

SHA256:
094780240fb440fc550326fbb3797ee60d26cb9e776374fcbc2c0645818830c6

Provenance: OWNER_ATTESTED, not third-party legal certification.

It is reusable for the same personal, noncommercial, private/local, read-only public-market-data research scope. Do not ask the Owner to repeat the same attestation. Do not extend it to private account access, trading, commercial redistribution, proxy/region circumvention or a known venue/jurisdiction prohibition.

## 4. Source baseline

baseline/program-j/ is a read-only Program J snapshot copied from the accepted v0.7.0 local workspace. The manifest records 323 files and exact SHA256 values. Verify it before dispatch.

Do not edit baseline/program-j/ or historical v0.7.0 files. New implementation must use a task-specific isolated workspace under workspaces/.

The prior v0.7.0 task V070-SOL62-PERSONAL-MVP-LAYER1-PUBLIC-01 was NOT_STARTED and work_root_created=false. Its Controller receipt remains immutable. The v0.8.0 R1 task has a new ID and new work root; verify no worker was started elsewhere before dispatch.
Historical receipt: controller-decisions/V070_SOL62_PERSONAL_MVP_THREE_LAYER_API_CONTROLLER_DISPATCH_20261118.json. Prior plan acceptance: controller-decisions/V070_PERSONAL_MVP_THREE_LAYER_REBASELINE_CONTROLLER_PLAN_ACCEPTANCE_20261118.json.

## 5. Historical independently accepted checkpoint — 2026-11-21 19:58 +08:00

Read actual controller-decisions and sealed H4 workroot before each current claim; this is a dated evidence checkpoint, not a future authority guarantee.

- R1/B1/B2/B3/B4/B5 and H1, H2-A, H2-B, H3 Phase A, H3-B Gate A and A1 post2 were accepted within respective OFFLINE_ONLY scopes.
- **H4 S2–S5 consolidated readiness:** SCOPED_ACCEPTED_H4_S2S5_OFFLINE_INTEGRATION_READINESS_ONLY. Controller decision controller-decisions/V080_CONTROLLER_H4_S2S5_CONSOLIDATED_OFFLINE_SCOPED_ACCEPTANCE_20261121.json (2026-11-21 19:58 HKT). 103/103 seals, 336/336 independently repeated PASS, zero FAIL/SKIP; seven frozen Python and seven Node V1 goldens, two reproducible candidate wheels. No real operation grant.
- H4-A S2: post3 two mocked GET, known weights, NOT_EVALUATED and no cards; genuine S2 remains **BLOCKED_PRODUCTION_AND_INPUT_NOT_AUTHORIZED** (Owner local eligibility/egress/UID/CA and separate protected rollback witness and final exact dual authorization missing).
- H4-B S3: mock market plan accepted only OFFLINE; history fundingRate general IP REQUEST_WEIGHT remains UNKNOWN. Genuine full market scan NOT_AUTHORIZED.
- H4-C S4: mock proposed quota/sender/unknown-delivery behavior accepted OFFLINE; real Feishu app/tenant/identity and authenticated callback/UID not approved.
- H4-D S5: deterministic Hermes/QUANT mock integration accepted; real source→Feishu→human loop NOT_OBSERVED. Production cold-start latency remains unverified.
- S6 continuing bounded operation NOT_AUTHORIZED; Pi P2 OWNER_DEFERRED / NOT_DISPATCHED; future QI1/QL1/QB1/QR1 NOT_DISPATCHED; real B3 user account and TRADE disabled.
- **No new Neon worker was dispatched by the H4 acceptance:** receipt field new_worker_dispatch_issued=false. A future task V080-NEON-S2-A1-OWNER-LOCAL-READINESS-01 is not Controller-dispatched unless an actual later matching receipt exists. However the Owner may expressly start a fully scoped nonprivileged OFFLINE task under OWNER_DIRECT_OFFLINE_STARTED without a redundant JSON.
- The executable repository root AGENTS.md contains historical R1-era blocking text. Canonical 2026-11-21 [Owner Direct Offline Protocol](../../project/V080_OWNER_DIRECT_OFFLINE_TASK_EXECUTION_PROTOCOL_20261121.md) governs future Owner-forwarded offline tasks; do not treat that old R1 warning as a universal formality.

Source of truth: current receipts, [Project Home](../../project/V080_PROJECT_HOME_20261118.md), [Roadmap](../../project/V080_ROADMAP_AND_GATES_20261118.md), and H4 sealed workroot workspaces/lt-v080-sol62-h4-s2s5-consolidated-readiness-01/.

## 6. Historical 2026-11-21 Controller responsibility — superseded for current task queue

1. **Do not redo H4:** H4 S2–S5 consolidated OFFLINE acceptance is already independently signed with 336 tests and 103 sealed files. Its receipt explicitly issued no new worker dispatch.
2. **Reconcile a future Neon S2 A1 Owner-local readiness card:** if the Owner explicitly forwards the complete bounded offline card to Neon with EXECUTE, Neon can start OFFLINE in its isolated root as OWNER_DIRECT_OFFLINE_STARTED, even if an independent Controller dispatch JSON is absent. If the card merely exists and no Owner instruction/receipt exists, it remains DRAFT_ONLY. Never invent Controller authorization or allow multiple writers.
3. Formal Controller dispatch remains the default option. Future offline task cards MUST choose CONTROLLER_DISPATCHED, OWNER_DIRECT_OFFLINE_ALLOWED, or PROPOSAL_ONLY and must not instruct execute-now plus await-another-receipt.
4. S2 actual Binance 2 GET needs Owner-local venue eligibility, actual UID/CA/direct egress, independent protected dual-store rollback witness, final exact signed scope and distinct real activation. No real request follows from offline work.
5. S3 full market requires authoritative fundingRate history general-IP weight or separately approved alternative; S4 real Feishu requires authenticated production sender/inbound identities and callback/UID; S5 authentic human-use data after all gates. S6 recurrence independent.
6. After genuine S5 first baseline, pursue QI1 + QL1, then QB1 + QR1; QN1/QM1 deferred. Pi P2 only as later Owner-authorized OFFLINE candidate while H runs, never a second sender.
7. Preserve actual Controller/Owner provenance and H4 accepted seals. Scope of this document/Owner workflow change is documentation, **not automatic task execution or external activation**.

Read [Owner Direct Offline Task Execution Protocol](../../project/V080_OWNER_DIRECT_OFFLINE_TASK_EXECUTION_PROTOCOL_20261121.md) and the [H4 progress sync request](V080_OWNER_0C_H4_PROGRESS_OFFLINE_START_SYNC_20261121.md).

## 7. Model routing

- GPT-6.2 Astra: priority Codex lane for architecture, quantitative methodology, hard research and explicitly scoped high-value execution.
- GPT-6.2 Sol: selective reduced-share complex engineering; preserve critical integration, release continuity and distinctive task fit.
- Gemini 4 Neon: preferred executor for most suitable Sol-equivalent complex engineering and research.
- Orchestrator (Neon): exact model `gemini-pro-orchestrator-neon` for Neon-class work NOT requiring sustained high-level reasoning throughout; effort is provider-managed/not exposed. Use standard Gemini 4 Neon with explicit High/XHigh for sustained high-level work.
- GPT-6.2 Sol Max: high-intensity lane within Sol's role, not a separate controller or queue.
- Gemini 4 Hydrogen: simple bounded engineering, fixtures, docs and mechanical QA; not a fallback for complex work.
- Gemini 4 Neon WEB CHAT and ChatGPT GPT-6.2 Sol WEB CHAT: coequal combined 1-A/0-C, each can audit, plan, prepare complete worker prompts and serve as accountable Controller for a named task. Mutual evidence challenge, one queue, no duplicate dispatch.
- No project-level Orchestrator role; the Orchestrator (Neon) provider mode is a Worker, not a new dispatch or acceptance authority.
- Parallel Sol/Neon work requires separate task scopes, isolated worktrees, explicit non-overlapping write sets, frozen interfaces and one named integration owner. If these conditions cannot be met, use one core writer sequentially.
- Record the actual model ID/variant shown by the execution interface; do not infer a version from the Gemini Neon nickname.

## 8. Three-layer API controls

Layer 1 public GET only; no account key.
Layer 2 signed GET only with a separate local read-only key.
Layer 3 disabled.

All R1/B1–B5 artifacts have only scoped offline acceptance; this never authorizes genuine Binance requests. The optional B3 account layer is offline-only, and a real Futures read-only permission set still requires independent proof and activation.

Binance describes Enable Reading as GET-only and exposes enableFutures separately. If the required Futures USER_DATA endpoints cannot be accessed with a permission set proven read-only, leave Layer 2 DISCONNECTED. Do not enable a Futures permission whose TRADE implications are unclear. Never ask for API Key/Secret in chat.

No private payloads in GitHub, Controller bundles, cloud uploads or Feishu. No private user-data WebSocket stream in the current strict GET-only layer because listenKey lifecycle requires non-GET control calls.

## 9. Personal mode versus Strict Research

PERSONAL_MVP may use normal OS synchronization, monotonic elapsed-time, Binance serverTime offset, configurable freshness, dynamic rate budgets and Owner-controlled local retention.

Do not require NTS, hardware witnesses, a blanket 50ms wall-step veto or 24-hour purge for this personal mode. Do not alter Strict Research, protected/holdout history, strict Source/E1, strict Shadow or economic validation. Personal evidence cannot be promoted to those qualifications.

## 10. Acceptance and governance

- Worker PASS is not independent review PASS.
- Independent architecture challenge is not implementation acceptance.
- Either Owner-appointed web 0-C may be the accountable reviewer/disposition writer for a named task, after independent evidence and resolution of material peer objections. No Worker self-acceptance.
- Preserve actual command logs, fail-first tests, negative/boundary tests and SKIP counts.
- Never edit historical Controller decisions; issue new supplemental records.
- Keep one primary writer per work package. Sol and Gemini Neon may execute parallel packages only when Controller-approved scopes, isolated worktrees, explicit non-overlapping write sets, frozen interfaces and one integration owner are in place.
- No automatic live API call follows from offline L0 acceptance.
- No trade, withdrawal, transfer, order mutation or host/network change follows from this baseline.

## 11. Owner-facing status format

Report:
VERIFIED → BLOCKED → one recommended Controller action → falsifiable acceptance → conditional roadmap.

State clearly whether an item is owner-directed, worker-delivered, Controller-dispatched, Controller-accepted or live-operational. Do not invent percentages or claim that R1 has started before a worker handoff exists.

## 12. Canonical documentation branch and prompt-card rules

GitHub docs/engineering is the sole canonical writable source for all project documentation. This includes product baseline, architecture, API matrices, roadmap, role definitions, task cards, handoffs and new-chat prompts.

The v0.8.0 branch is the executable code/runtime baseline. Do not update canonical project documentation there. For documentation changes, commit only documentation files to docs/engineering and report the exact commit SHA and links. Do not merge docs/engineering into v0.8.0 or change the repository default branch.

Every complete Owner-facing prompt and worker task card must follow docs/project/V080_PROMPT_COPY_CARD_STANDARD_20261118.md. Use one compact card per distinct prompt, with truthful state and a full exact prompt copy action. If a dedicated clipboard action is unavailable, use a complete copyable writing/code block. Never use a decorative button, truncated payload or summary-only copy.

A task prompt FILE alone is not an execution order. The accountable web Controller 0-C is the default formal dispatcher and scoped acceptance authority for that task, but an explicit Owner EXECUTE message for a complete bounded OFFLINE task is a valid direct-start mode even without a separate Controller JSON. Record OWNER_DIRECT_OFFLINE_STARTED; never pretend it was Controller-dispatched. Real capabilities still require independent grants.

## 13. Owner model-routing update — 2026-11-19 (historical; superseded for future routing by 2026-11-27 override)

Gemini Neon replaces Gemini Argon for future complex engineering assignments. Neon is a peer-level alternative to GPT-6.2 Sol in the Owner's project routing. Use it when Sol quota/capacity is insufficient or for genuinely independent parallel engineering work. Apply the same complete prompt, isolation, tests, evidence and final Controller acceptance requirements as Sol. Do not retroactively rename historical Argon work. Follow docs/project/V080_MODEL_ROUTING_POLICY_20261119.md. This update changes model routing only; it grants no additional API, credential, deployment, private-account or trading permission.

## 14. Latest Owner sequencing override — 2026-11-20

**H_FIRST_THEN_PI_DURING_FIELD_TRIAL** supersedes the earlier *future* Hermes/Pi parallel development plan. Pi P1 architecture and corrected Hermes H1 P0 reference are now independently accepted in their offline scopes. Do not commission Pi implementation, provider testing, SDK installation or a second bot until real authorized H use has begun. Engineering capacity focuses on accepted H1 reference, separately authorized genuine B5 source, approved Feishu DM delivery and first operational Hermes+QUANT feedback. Start a single bounded Pi P2 offline comparison **during continuing H real-use measurements**, after the first operational baseline and a new Owner/Controller dispatch. Hermes is the sole sender throughout. Read docs/project/V080_HERMES_H_FIRST_PI_FIELD_TRIAL_SEQUENCE_20261120.md before proposing any new Agent task. No authorization is created by this policy update.

## 15. Trading Intelligence long-range product roadmap — Owner 2026-11-21

After S5 actual Hermes+QUANT loop and during S6 controlled observation, prioritize QI1 + QL1. The AI analyst supplies source-bound, time-bounded opportunity reasoning and critique; a deterministic truthful first card always remains deliverable without the model. The lifecycle engine records independent market, delivery, human, model and outcome axes; hypothetical path results do not become verified realized PnL. Once that foundation is accepted, QB1 provides reproducible cost-aware no-lookahead research; QR1 proposes falsifiable hypotheses and runs controlled tests with human-approved strategy-version promotion. QN1 event/news and QM1 multi-market adapters are deferred. Keep Hermes/Pi as replaceable runtimes behind stable domain contracts. This is roadmap adoption, not permission to implement or activate any listed capability.

## 16. Owner 2026-11-21 anti-deadlock directive for all worker tasks

**Do NOT repeatedly tell an Owner who has explicitly forwarded a complete OFFLINE task to get another Controller dispatch receipt.** If named task, workroot, write-set and offline safeguards are clear, start the safe parts, log OWNER_DIRECT_OFFLINE_START inside the isolated root, produce evidence for 0-C independent acceptance. Never self-start from proposal-only discovery, self-accept, forge a receipt, overlap an active writer or use this as a real external/production grant. The source-root historical R1 AGENTS.md text cannot silently override this latest canonical Owner-direct offline rule. See [protocol](../../project/V080_OWNER_DIRECT_OFFLINE_TASK_EXECUTION_PROTOCOL_20261121.md).
