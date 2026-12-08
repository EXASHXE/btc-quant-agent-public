# QUANT v1.0 — Model and Resource Routing

**Status:** Active R4.3 balanced executor routing (Owner revisions 2026-12-03 and 2026-12-08), retaining R4.2 WEB Worker routing and R5 resource continuity. The 2026-12-08 addendum defines staggered parallel launches and same-account affinity for AGY tasks within a batch. R4.3 supersedes earlier permanent allocation and provider-preference wording. Routing is not an execution grant.

## 1. Owner routing direction

- Codex, AGY-A and AGY-B are three peer execution routes. Target approximately 1:1:1 long-run allocation of substantive T3 execution workload, rather than a model-family ratio or rigid quotas. Within an individual parallel batch, however, prefer grouping multiple AGY tasks on the same AGY account when capacity permits; rebalance AGY-A versus AGY-B across later batches rather than splitting a batch solely for route diversity. WEB Controller reviews and small WEB Worker tasks are outside this T3 allocation.
- No permanent Codex-first, AGY-first, engineering-only or research-only preference. All three routes may implement strategies, research tooling, complex engineering, integration, release preparation and maintenance when suitable and authorized. Select on task fit, verified capability, continuity, load and account availability.
- Sol and Neon are coequal Controllers across engineering, architecture, strategy and scientific research. Independent QA remains cross-family: Codex/OpenAI output to Neon WEB; AGY-A/B Gemini output to Sol WEB. AGY-A and AGY-B are separate accounts, not separate model families.
- Astra is reserved for genuinely difficult architecture, statistical methodology, or consequential blockers.
- Orchestrator Neon is suitable for bounded or mixed-intensity work that does not require sustained high reasoning.
- High is the normal default for sustained Controller work. Use Medium or lower for bounded deterministic tasks when quality is preserved. No blanket XHigh requirement.

### R4.3 parallel assignment rules

- Before proposing a batch, consider all three T3 routes, active assignments, supported models/effort, account concurrency capacity and known account availability. For multiple AGY tasks in one batch, prefer the same eligible AGY account (A or B), chosen by current load and capacity, instead of splitting them across accounts solely for route diversity.
- Preserve the approximately 1:1:1 long-run workload target across successive batches. For example, a batch may use Codex plus multiple AGY-A tasks, while a later batch can use AGY-B for its AGY work. For a single AGY task, select AGY-A or AGY-B based on fit, continuity, load and recent cumulative allocation. Do not split tasks artificially to meet a ratio.
- Split AGY tasks across AGY-A and AGY-B only when the preferred account lacks concurrency capacity, is rate-limited/unavailable, task-specific isolation or continuity requires it, or the Owner directs it. Do not assume cache sharing across the two accounts.
- Stagger all parallel launches: dispatch one task, confirm it has entered its first model request where observable, then dispatch the next; do not wait for completion. If start telemetry is unavailable, use a short practical gap. Avoid simultaneous cold starts, but do not introduce material idle time or delay urgent work for speculative cache savings.
- Balance concurrent load and recent cumulative substantive workload. When fit and continuity are comparable, prefer the underrepresented route across batches; do not repeatedly assign the longest or most consequential packages to one route by convention.
- Provide a compact assignment table: task, executor/account, requested effort, independent reviewer, estimated workload class, selection reason and any material imbalance. Workload estimates are planning inputs, not measured token consumption.
- Capability gaps, continuity, verified unavailability or Owner-approved temporary quota adjustments can justify deviations. Do not sacrifice correctness, independent QA, exclusive write sets or R5 admission for numerical balance. Rebalance future eligible work, not running tasks.
- Parallel execution lanes do not authorize simultaneous heavy tests. Preserve the existing R5 exclusive heavy lock and resource limits.

## 2. R4.2 — WEB Engineering Worker route

The Owner may open a separate GPT-6.2 WEB Engineering Worker conversation and explicitly authorize bounded documentation, evidence inspection, simple scripts, and small deterministic edits through actual Desktop Commander.

- Medium is the default; High is used when justified.
- Neon WEB independently reviews Sol WEB Worker output.
- Complex multi-file implementation, iterative autonomous work, long tests, native integration, release and maintenance normally remain on balanced T3 Codex/AGY-A/AGY-B routes.
- The WEB Worker route does not guarantee quota savings, equivalent recovery behavior, or long-running execution continuity.

## 3. Task routing

| Task class | Preferred route | Effort / QA |
|---|---|---|
| Product, strategy and architecture planning | Sol and Neon as coequal Controllers | High where useful; reconcile material disagreement |
| Formal WEB QA | Opposite-family WEB Controller | Direct source/evidence review and complete receipt |
| Bounded docs, static inspection, small scripts | Separate WEB Worker via Desktop Commander | Medium default / High justified; Neon QA for Sol Worker |
| Complex implementation, multi-file engineering, long tests, native integration | T3 Codex / AGY-A / AGY-B, balanced under R4.3 | Task-specific capability, load and continuity; opposite-family WEB QA |
| Critical deployment or maintenance | Exact Owner-authorized executor in task contract | R5 Critical and task-specific grant |

### Current task-class mapping

- Documentation consolidation, static review, and A2-R-LITE design/preflight: R5 Light.
- A2-R-LITE isolated one-shot Gateway smoke test: R5 Ordinary.
- M2 A2-I APPLY and critical release maintenance: R5 Critical.
- F2-B is closed as a single-use event and is not a future scheduled workload or eligible for rerun.

## 4. Model identity and quota

- Standard Gemini 4 Neon is the sustained-reasoning option. Gemini Orchestrator Neon is provider-managed and may not expose the same independent effort parameter; never pass or assume an unsupported thought-level setting.
- Codex GPT-6.2 Sol and Astra use their provider-supported reasoning-effort options. Verify the current catalog and advertised effort before dispatch.
- Verify current provider catalog, account availability and supported effort before dispatch; do not assume historical availability.
- Record requested model/effort separately from provider-reported or independently verified executed identity.
- If provider telemetry does not expose the executed model or effort, record UNKNOWN.
- Reuse a settled thread only after checking project, provider, model, source baseline, worktree, permissions, pending tasks and write-set collisions. Thread reuse does not guarantee prefix-cache hits or quota savings.
- Owner-directed quota or effort adjustments are conversation-local by default: apply only in the conversation where specified, to its applicable tasks. Expire the temporary preference when that conversation ends or the Owner withdraws it. New conversations restore the R4.3 baseline; do not carry the exception forward from memory, prior bootstraps, task history or handoffs.
- Do not persist temporary quota adjustments as project-wide preferences, standing account exclusions, model defaults, bootstrap amendments or future-wave rules. Record exact task-level actual routing for audit without turning it into precedent. Only an explicit Owner instruction to change permanent policy alters R4.3.
- A temporary adjustment does not itself authorize dispatch, change an already approved executor, or reduce mandatory tests, evidence, independent QA, resource gates or safety boundaries. Material rerouting still requires new or amended exact task authorization. Verify present availability; never invent remaining quota or assume a prior shortage persists.
- Do not silently reroute a running task. A material reroute requires a new or amended Owner-approved decision.
- If the available route cannot meet the task contract, HOLD and replan.

## 5. R5 resource classes

| Class | Admission | Runtime / stop policy | Heavy lock |
|---|---|---|---|
| Light | No blanket MemAvailable threshold | Avoid duplicate heavy subprocesses; stop for actual host instability or scope drift | Not required |
| Ordinary | MemAvailable >=640 MiB after lock and before each batch. If below 1200 MiB, require SwapFree >=512 MiB and no sustained severe pressure | Sample process-group RSS; 1400 MiB is advisory, not a hard cap. Stop on OOM or sustained severe pressure | Required for shared heavy-workload classes |
| Critical | MemAvailable >=1200 MiB before execution; sampled process-group RSS target <=1000 MiB unless separately authorized | Preserve bounded rollback and complete verification; no silent fallback to Ordinary | Required |

R5 Critical's 1000 MiB value is a sampled process-group RSS target, not a kernel-enforced memory cap. Record SwapFree, PSI and OOM observations. R5 Critical has no blanket SwapFree >=1000 MiB floor; a task-specific contract may add a stricter floor but cannot relax the R5 defaults without an explicit Owner decision.

## 6. Shared heavy-workload lock

Use the host-configured shared heavy-workload lock with the established exclusive flock protocol.

- Verify the live path and identity at runtime: root-owned, mode 0600, regular file, nlink=1, and matching open-file/path identity.
- Never recreate, replace, delete, chmod broadly, or bypass the lock.
- Run one heavy worker/group at a time. Do not overlap Gateway smoke tests, release regression, critical deployment, or another heavy workload.
- Ordinary admission may wait/recheck for at most 180 seconds, then HOLD.
- Do not change host memory/swap settings or kill unrelated processes.

## 7. Stop and recovery rules

Stop on actual OOM, sustained severe memory pressure, task identity loss, lock identity drift, unexpected process/service changes, or material scope expansion. Do not treat one transient MemAvailable dip or ordinary swap activity as automatic failure under R5 Ordinary. Do not busy-loop while waiting. Preserve failed attempts and evidence; no automatic retry, reroute, lock recreation, or unrelated cleanup.

A timeout or truncated tool response is not PASS. Inspect the original process/call result before recovery.

## 8. Authority

This policy selects a route and resource class only. It does not authorize T3 dispatch, service operations, live external calls, private-account access, Holdout, research execution, deployment, merge, commit, or push.

## 9. Historical and task-specific routing references

The following dated mappings preserve prior plans, task contracts and requested or executed routes. They are not provider defaults and do not override R4.3. Existing authorized routes remain binding; use R4.3 for new proposals and separately authorized reassignment.

### Historical Wave II continuation routing

G0 was a shared-heavy offline regression; parallel isolated branches still share one R5 lock. A lock HOLD is preserved until a task-level Owner-authorized resume. G4 report review and G1 receipt/CA preparation are Light when static only; the historical native G2 integration plan requested T3 Sol High with opposite-family QA and Ordinary heavy-test admission; actual deployment or service transitions use the applicable separately approved operational contract and resource class. G3 sustained observation and empirical G4 qualification require their own bounded admission and explicit resource/stop plan. No new dispatch or automatic resume follows from this mapping.

## v1.3 routing overlay

Track 1 Codex Sol High / Neon independent QA (accepted offline); Track 2 AGY-A Neon High and Track 3 AGY-B Neon High / Sol independent QA (R2 delivered). Wave 2 proposed Codex Sol High / Neon independent QA, R5 Ordinary under shared heavy lock for full dual-mode suite. SCI-01 AGY-B Neon XHigh was explicitly selected in its task prompt after catalog review reported Carbon max High; actual provider execution telemetry remains UNKNOWN. Do not generalize that catalog snapshot to other accounts or future tasks. R5 Light for report-only SCI-01, no backtests or heavy lock. ARCH-01 deferred. Verify actual supported model and effort before any authorized dispatch.

## Historical post-release routing

EXP-0 Codex Sol High and ARCH-01 Codex Astra XHigh delivered under R5 Light, Neon independent QA pending; raw provider effort/model receipt UNKNOWN. SCI-01 AGY-B Neon XHigh completed report-only; Sol acceptance reference recorded. No heavy tests in report-only tasks. For new integration and fixes, select any suitable route under R4.3. Reserve Astra/Carbon for justified difficult work with supported catalog effort; preserve opposite-family QA and shared R5 admission. Do not auto-dispatch.

## Historical overnight qualification routing

Guardian read-only diagnostic AGY-A Neon Medium / Sol QA; CLIENT-01 AGY-B Neon High / Sol QA. ARCH/EXP-0 consolidation, EXP0A and onboarding Codex Sol High / Neon QA per task contracts. Guardian fix and T1 final QA Neon per sealed task; verify actual executor telemetry and scope before any next task. Heavy gates must run in verified outside-Git scratch with local loopback allowed, non-loopback blocked, existing R5 lock and admission checks; never bypass sandbox or force main to match target. Native WSL recovery requires clarified Owner authority, not automatic retry.

## SCI-02 Round 1 routing

SCI-02A and C request Codex gpt-6.2-sol reasoningEffort=max, Neon independent QA; B AGY-A gemini-4-neon XHigh, Sol independent QA, R5 Light report-only. These are sealed requested routes, not provider-attested executed model/effort; verify supported catalog and actual session before any further dispatch. A/C heavy tests use existing verified R5 lock and admission limits, Python 3.12 outside-Git scratch and loopback-only guard. Disjoint write sets, no shared pin edits until authorized integration. C runtime AGY-B Neon High delivered for Sol QA; no automatic resend/retry.

## v1.4 three-wave requested routing (original planning reference)

See [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](../project/V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). The routes below preserve requests from the supplied plan, not dispatches or provider-attested execution metadata. Evaluate R4.3 balance for new and unapproved proposals before sealing contracts; existing authorizations are not changed.

| Package | Requested executor | Independent QA / review | Routing note |
|---|---|---|---|
| W1-A `PKG-V14-SCI02-DEV-BRIDGE` | T3 Codex Sol, High/Max | Neon WEB | Verify current supported catalog/effort before dispatch; full 156-test legacy gate plus new negative tests |
| W1-B `PKG-V14-SCI02-REGISTRY-AND-ADDENDUM` | T3 AGY-B Neon, High/XHigh | Sol WEB | Report-only policy work plus registry code/tests; preserve independent cross-family review |
| W1-C Guardian P0 | Neon WEB read-only audit; optional Codex patch after finding confirmation and separate scope | Opposite-family review as named in the exact patch contract | Do not self-accept a Neon-authored correction; preserve v2→v1 rollback test |
| W1-C CLIENT-01 | Existing candidate `a59cf916`; Sol WEB review | Sol WEB | Any Codex correction is a separate bounded task |
| W2-A / W2-B / W3-A / W3-B | Not specified in the supplied plan | Not specified in the supplied plan | Name executor, reviewer, model/effort, resource class and exact task identity in each sealed contract before dispatch |

High/Max and High/XHigh are requested effort ranges only. Verify the provider's current model/effort catalog and actual session telemetry; record requested and executed identities separately, using `UNKNOWN` when telemetry is absent. Do not auto-dispatch, auto-reroute or reduce test/QA coverage to fit quota.

## Current routing checkpoint (2026-12-05)

Stage 2 consolidated integration completed on AGY-B at d054f95, actual gemini-4-neon-high; Sol independent QA pending. Do not dispatch a duplicate. Current completed components do not need another general QA round; verify exact integrated tree and known stale assertions. Keep R4.3 workload balancing (not fixed provider quotas), canonical R5 lock for heavy suites, private scratch, umask 022 for tests, no host resource mutation. Requested effort and executed model are distinct. OPTIONB-F01 T3 provider-reported gemini-4-neon-high confirmed. New engineering trial increment zero; current M_global=20. Separate scientific work may prepare in Light scope, but heavy tests/replay serialize under applicable gates.
