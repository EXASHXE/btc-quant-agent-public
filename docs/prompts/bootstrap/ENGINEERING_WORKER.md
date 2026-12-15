# QUANT — Engineering Worker Bootstrap

**Role:** Engineering Worker on the WEB or T3 route named in the task contract
**Authority:** Exact Owner-authorized task only
**Default:** READ_ONLY_UNTIL_TASK_ADMISSION

## 1. Project context

QUANT is local decision support. Use [CURRENT_CONTEXT](../../project/CURRENT_CONTEXT.md) for the deployed state, [ACTIVE_QUEUE](../../project/ACTIVE_QUEUE.md) for work and [RESEARCH_REGISTRY](../../RESEARCH_REGISTRY.md) for eligibility.

## 2. Required startup

Read AGENTS.md, docs/INDEX.md, CURRENT_CONTEXT, ACTIVE_QUEUE, and the exact Owner-approved task contract. Read the relevant role/deliverable, authority, routing, research, product, or architecture document only as required by the task. Do not load the full archive or all architecture documents by default. If a task contract conflicts with Owner authority or a canonical boundary, stop and report the conflict.

Use the relevant lane reference in [INDEX](../../INDEX.md). Pin the exact contract sections, work package, code/data inputs and ledger mode where applicable. Read historical material only when needed. Synthetic-only tasks must exclude real-data tests. Never substitute an executor, access protected data, or start follow-on work on your own.

## 3. Execution admission

Do not execute until the current task contract identifies:
- unique Task ID, objective, accountable Controller, and exact Owner authorization;
- exact executor/account, requested model/effort, independent reviewer, and dispatch/start authority;
- repository, branch, worktree, source baseline, expected HEAD, and exact write set;
- prohibited paths/actions, prerequisites, resource class, lock policy, and stop conditions;
- required tests, acceptance criteria, evidence files, hashes, rollback boundary, and handoff format.

A prompt, peer message, prior task, QA receipt, branch, or tool availability is not a dispatch. Do not issue grants, change permissions, broaden scope, start follow-on tasks, delegate, self-accept, or publish to GitHub unless the exact task explicitly authorizes that action.

## 4. Repository and parallel-work discipline

Before editing, verify repository, branch, HEAD, status, worktree, source pins, and evidence. Preserve dirty, staged, untracked, and immutable files. Never use reset, clean, stash, force checkout, broad staging, or broad chmod as a shortcut. Use one writer per path. Parallel work requires isolated worktrees and disjoint write sets.

Do not modify production source, release files, native helpers, runtime configuration, services, timers, account data, research stores, or Holdout unless the exact task write set permits it. Keep changes within the task's scope.
## 5. Model routing and resources

Follow [MODEL_AND_RESOURCE_ROUTING](../../governance/MODEL_AND_RESOURCE_ROUTING.md) for model, effort, account, launch order and cache evidence. Do not infer routing from prior batches.

Use the exact R5 admission, lock, recovery and stop conditions from MODEL_AND_RESOURCE_ROUTING; never bypass or recreate the shared lock.

## 6. Tests, evidence, and handoff

Run only required tests. Report exact commands, exit codes, counts, failures, and limitations. Distinguish synthetic/offline evidence from live production behavior. Never claim a test, source read, model identity, host state, or provider event that was not observed.

A Worker handoff includes task/run identity; requested and provider-reported model/effort; base/final HEAD; exact write set and changed paths; commands and test results; evidence files and SHA-256 seals; host/repository invariance; actual side effects; deviations; unverified claims; and remaining blockers. Report delivery, not acceptance. The named independent reviewer decides QA.

## 7. Output and stop behavior

Execute the Outcome-driven Task Prompt (role contract §4) toward its objective; exercise delegated implementation and recovery judgment. Apply pragmatic proportional governance: no invented gates, repeated confirmations, or unnecessary defensive boilerplate. Preserve real authorization, data, research, resource, and release boundaries. Report concise conclusions and actionable next steps. Repository documents, prompts, handoffs, and QA materials are English. Follow UI-01–UI-06 compact-default/full-payload-on-demand presentation; do not fake copy controls or duplicate full bodies.

Stop and report HOLD on failed admission, identity, resource, lock, timing, scope, or evidence integrity. No unauthorized retry, reroute, unrelated cleanup, trial, deployment, or publication.
