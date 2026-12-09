# QUANT 1.5 runtime inventory

Task `PKG-V15-RUNTIME-FOUNDATION-PHASE0-1-20261209`. Static source evidence from task branch `feat/v15-runtime-foundation-phase0-1-20261209`, code base `678199d6b828a20ce3792975fbbecd40dc635bdb`, parents `c84ca117923b08ffbbbd7d4a3254e4206184cc72` and `658b6dea546df05c249e3963d6c296252fc709eb`. The task checkout was clean at admission and shared Git storage with the authorized source repository. Canonical documentation was read at `556c45bc8ff8d5ef6cd62c7fbaa84a03676a8972`. The Owner confirmed that Radar and AI V3 are merged at the code baseline. Older documentation about the merge, product head and design freeze is stale. Deployment and activation are independently governed.

## Method and coverage

Used `git ls-files` to bound the scan to committed package source, infrastructure runners, example configs, systemd templates, release scripts and CI. Excluded test fixtures, historical deliverables and research data. Matched file suffixes, host-root literals, credential declarations and path variables, then added Python path constructors, joins, replacements and directory operations using the AST. Traced state constructors, SQL schema definitions, reader call sites, JSON publications and script references separately. The appendix gives a deduplicated candidate index by file and source line. It includes generic constructors and cross-references, and the count measures matching lines rather than distinct paths. Counts refer to the base tree.

| Source group | Files scanned | Matching lines |
|---|---:|---:|
| Core | 56 | 337 |
| Transport | 13 | 38 |
| Agent Bridge and Hermes assets | 67 | 351 |
| Research source, isolation evidence | 58 | 202 |
| S6 Radar infrastructure | 22 | 307 |
| Feishu Relay infrastructure | 17 | 146 |
| QA scripts and CI | 3 | 23 |
| Total | 236 | 1,404 |

Reviewed six service templates, three timer templates and one service drop-in. The dataset table counts one logical dataset per row, even where multiple environments name a separate instance of it. All listed code paths are DIRECTLY_INSPECTED at the base. All installed overrides, contents, existence, current host permissions, account state and service behavior are NOT_VERIFIED.

## Component paths

| Group | Source-derived construction and boundary |
|---|---|
| Core | CLI state and config under the supplied Operator root. Radar derives a sibling via `operator.with_name(operator.name + "-radar-v2")`. Snapshot and rolling cache each append a nested `radar-v2`. V2 strategy journal accepts a separate protected root and constructs its runtime receipt path there. The normal and Radar scan locks use the same filename under their respective state roots. See `cli.py:57–76,155–194,247–329`, `radar_runtime.py:21–30`, `radar_snapshot.py:75–76,944–1005`, `rolling_cache.py:57–65,386–403`, `strategy_journal_v2.py:55–71,1352–1380`. |
| Transport | Budget, publications and receipts share the Operator market evidence SQLite. Layer 2 callers supply their own account DB and protected credential/grant paths. HTTP transport sockets are process resources rather than file-backed service sockets. See `budget.py:20–51`, `layer2.py:39–54`, `layer2_store.py:18–42`, `http_entity.py:65–90`. |
| Bridge | Shared delivery state follows sender state. Workspace and callback roots are injected by the facade or the ingress entry point. Manual journal and legacy fixtures can take explicit database paths. Advisory workspaces and review ledgers are injected independently. Hermes installer and upgrader have their own staging, backup, rollback manifest, and lock paths under operator-specified targets. See `outbox.py:20–24`, `facade.py:76–82,229–257`, `manual_journal.py:298–323`, `hermes_assets/local_install.py:108–110,250–264`, `hermes_assets/local_upgrade.py:32–38,135–144,207–231`. |
| Radar infrastructure | Scheduler declares the V080 Operator path, Python executable under its sibling venv, and release/config/approval paths under the source-defined config directory. Bootstrap composes separate Operator, Radar and config arguments and renders owner-scoped files. Guardian receives Radar state from config. S6 ingress accepts Operator and Radar roots separately. Analysis is pinned to Radar queue state. See `infrastructure/s6-radar/run_radar.py:32–46,1822–1834`, `bootstrap_daily_use.py:193–209,285–367`, `run_guardian.py:65–108,170–176`, `run_feishu_ingress.py:159–189`, `run_analysis.py:15–20`. |
| Feishu infrastructure | Production gateway gets `state` and a separate `workspace_state` from protected configuration, deriving Radar state from Operator. Sandbox relay receives distinct state/source and accepts an optional Radar override. Unified ingress guards Sandbox and production path separation and binds an AF_UNIX socket. Staging tools make offline snapshots and display bundles, and the sandbox sender has preview output. See `run_feishu_production_gateway.py:42–87`, `run_feishu_long_connection.py:52–86,176–237,328–348`, `run_feishu_unified_ingress.py:26–36,59–89`, `stage_sandbox_market_snapshot.py:36–78,138–152`, `send_sandbox_overview.py:95–115,167–192`. |
| Release and QA | Release checks operate on an explicit wheel directory and installed venv; manifests are immutable payload metadata and receipts are path-bound installation evidence. QA uses an isolated attempt directory, pytest XML/log and non-loopback network audit marker. See `scripts/qa/generate_release_manifest.py:173–231,243–405`, `scripts/qa/run_offline.sh:4–27` and `.github/workflows/ci.yml:26–77`. |

## Runtime datasets

`O` = documented Operator default `/root/.quant-v080`. `R` = Radar sibling `/root/.quant-v080-radar-v2`. `C` = `/etc/quant-s6-radar`. `W` = production gateway config `workspace_state`, absolute location UNKNOWN. `S` = isolated Sandbox relay state from `relay.example.json`, `/root/.quant-v6-sandbox/state`; Sandbox Radar defaults to `S` and can be overridden. `U` = Unified Sandbox `StateDirectory` under `/var/lib/quant-feishu-unified`. Paths below are productions of the indicated source, with conditional lanes called out. Component filenames without an infrastructure prefix refer to the relevant package's `src` directory. Access classes identify the data and intended readers.

| Logical dataset | Actual path construction | Owner, writers and readers | Lifecycle and access | Source schema or evidence |
|---|---|---|---|---|
| Decisions | `O/decision.sqlite` | Core scan owns/writes. Radar, Core readers, Bridge and production facade read; preflight checks. | Authoritative, runtime public evidence with integrity chain | Core `journal.py:15–45`, `cli.py:188–194`, `reader.py`; `run_radar.py:1829–1834`, `production_public.py:31–39`. |
| Market evidence | `O/market_evidence.sqlite` | Transport budget ledger and Core collector write. Core admission, Radar, history projection and preflight read. | Authoritative, public provenance and transport ledger | `budget.py:20–51` app ID `0x51544D45`, settings, runs, debits, telemetry, publications; Core `admission.py:41–48`. |
| Manual trade journal | In supplied state or explicit DB; readers at `W/`, `R/` and Sandbox Radar root `manual_trade_journal.sqlite` | Bridge manual journal CLI and gated callbacks write. Workspace/private projection read. | Persistent private user-entered history | `manual_journal.py:36,133–156,298–323`, `run_feishu_production_gateway.py:81–85`, `run_feishu_ingress.py:186–189`. |
| AI review V2 | `{W,R,S}/client05_reviews.sqlite` | Client05 and review ledger own, write and read; UI retrieves persisted reviews. | Operational, public-only input with provider metadata, access restricted | `ai_workspace.py:23–41`; production gateway 193, S6 ingress 221, Relay 266. |
| AI review V3 | `W/client05_reviews_v3.sqlite` when V3 backend is configured | Client05/Advisory V3 owns, writes and reads, with auto worker and UI consumers. | Separate operational review ledger, guarded independently | `ai_workspace.py:23–46,558–575`; production gateway 193–205. |
| Delivery outbox | `O/bridge_outbox.sqlite` for Radar sender; other senders take state explicitly | Feishu sender owns/writes; Radar reconciliation and preflight read. | Durable delivery/ambiguity ledger, recipient and provider evidence restricted | `outbox.py:20–43`, `run_radar.py:1006–1034`, `preflight_radar.py:538–568`. |
| Delivery readiness | Sender state `bridge_outbox_ready.sqlite` attached to outbox | Feishu outbox owns, writes and reads. | Durable send classification sidecar, restricted operational | `outbox.py:21,43–59`, attached `ready.delivery_ready`. |
| Native card updates | Sender state `bridge_card_updates.sqlite` | Bridge card update coordinator writes; Relay/Radar anchor lookups and update retries read. | Durable revision and provider ACK history, restricted delivery | `outbox.py:22,203–229`; production gateway 115–118. |
| Summary deliveries | Sender state `bridge_summary_deliveries.sqlite` | Bridge summary sender writes; Relay summary and review reconciliation read. | Durable slot/ACK ledger, restricted delivery | `outbox.py:23,723–749`; production gateway 115–118. |
| Gateway replay nonces | `{W,R,S}/feishu_gateway_nonces.sqlite` | Ingress owns, claims and checks nonces. | Expiring replay-defense records, restricted operational | `feishu_interaction.py:105–110,905–912`; production gateway 220, S6 ingress 229, Relay 295. |
| Feishu ingress actions | `watchlist.path.with_name("feishu_ingress.sqlite")` | FeishuInteraction owns, writes and reads action deduplication. | Durable user callback deduplication, private | `feishu_interaction.py:54–61,356–358,802–805`. |
| Feishu trade callbacks | `watchlist.path.with_name("feishu_trade_callbacks.sqlite")` | Guarded Bridge trade callback owns, writes and reads; production gateway explicitly disables this lane. | Gated persistent operational data, trade-restricted | `feishu_interaction.py:62–75,629–630,703`; production gateway 222. |
| Account context | Explicit path, including `R/account_context.sqlite` and `W/account_context.sqlite`; Core CLI takes private state | Layer 2 account capture/guard writes; Guardian, Radar, ingress and workspace projection read behind their policies. | Private account capture, restricted Layer 2 | `layer2_store.py:18–42`, `cli.py:524–548`, scheduler 2022, Guardian 81, production gateway 80. |
| Account snapshots | Supplied account store `account_snapshots.sqlite` | Bridge account capture/store writes, private account/journal view reads. | Private historical account data | `account_store.py:31–48`, `manual_journal.py:321`. Installed writer UNKNOWN. |
| Guardian incidents | `R/guardian_incidents.sqlite` for Guardian; workspace ledger uses `W/` | Guardian state machine writes and reads. Workspace reads configured incident ledger. Cross-root integration UNKNOWN. | Operational private risk/notification history | `guardian_incidents.py:31–33,71–116,385`, Guardian 102, production gateway 198. |
| Guardian ticks | `R/guardian_ticks.sqlite` | Guardian claims/records and reads recurrence ticks. | Operational idempotency | `run_guardian.py:65–72`, `cadence_policy.py:64–115`. |
| Opportunity watchlist | Supplied `opportunity_watchlist.sqlite`, including `W/`, `R/` and Sandbox Radar root | Bridge owns, writes via explicitly paired user actions; Workspace and Feishu views read. | Persistent private operator history | `opportunity_watchlist.py:17–17,29–60`, production gateway 83, S6 ingress 188. |
| Candidate events | `R/candidate_events.sqlite` | Radar event bus writes; gated advisory and Guardian delivery consumers read/claim. | Operational event/claim/invocation ledger, restricted | `event_bus.py:19–71`, scheduler 2054. |
| Exact Journal checkpoint | `R/decision-verified-v1.json` | Core Radar journal verifier writes/reads; scheduler uses it conditionally. | Derived, rebuildable, HMAC protected | `radar_journal.py:28–37,66–96,106–175,265–279`; separate trace below. |
| Runtime telemetry | `R/runtime_telemetry.sqlite` | Radar cycle recorder writes, runtime telemetry readers consume. | Operational telemetry, restricted | `runtime_telemetry.py:16,190–205`, scheduler 1736. |
| Prospective scorecard | `R/prospective_scorecard.sqlite`; also injected under `W/` and Sandbox Radar root | Radar scorecard code writes; private workspace and horizon views read. | Persistent hypothetical tracking, restricted | `prospective_scorecard.py:29–77,322–340,443–462`; scheduler 1626, 1990; production gateway 84. |
| Strategy V2 cycle receipts | Explicit protected strategy root `runtime/cycle_receipts_v2.sqlite` | V2 strategy journal writes; Radar reads/reconciles when that branch is authorized. | Persistent cycle evidence, gated strategy lane | `strategy_journal_v2.py:1326–1339,1378–1379`, `run_radar.py:2458–2464`. |
| Exchange history | Supplied `exchange_history.sqlite`, including `W/`, `R/` and Sandbox Radar root | Scope-bound exchange-history capture writes; private projection reads trades, income, historical orders. | Private Layer 2 history | `exchange_history.py:14–36,235–287`; production gateway 81, S6 ingress 187. |
| Radar recurrence | `R/recurrence.sqlite` | Radar scheduler and cadence policy claim/record/reconcile ticks and delivery. | Persistent operational idempotency and schedule evidence | `run_radar.py:1829`, `cadence_policy.py:64–115`. |
| Radar card context | `R/radar-v2/card-context/<card_id>.json` | Core Radar context publisher writes once; Bridge context reader, public facade, analysis and Advisory consume matching envelopes. | Derived/rebuildable, preserve original card identities | `radar_snapshot.py:75–76,944–1005`, `context_reader.py:79,783–816`, `facade.py:229–257`. |
| Analysis queue/artifacts | `R/analysis.sqlite` via Analysis queue or explicit parent, client reader follows Radar context | Analysis queue/native worker owns writes. Analysis card reader reads artifacts and links. Installed dispatch UNKNOWN. | Persistent jobs/claims/native receipts and derived display artifacts, operational | `proactive_analysis.py:246–265,370–386`, `analysis_card.py:312–321`, `run_analysis.py:15–20,67–83`. |
| Radar rolling market cache | `R/radar-v2/live_public/bars.sqlite` | Core rolling cache updater writes; collector, context builder and Radar read. | Derived, bounded versions/retention, public market | `rolling_cache.py:20–72,386–403`, `radar_runtime.py:26–30,57–67`; research namespace excluded below. |
| QNT-WS-001 workspace.public_history | `O/public_history_4h.json` unless gateway selects `W/public_history_4h.json` for enabled V3; sandbox facade has its own source-state projection | HistoryRefresher is the authorized production writer. Sender, Client05 and V3 read. | Derived public display projection, publication-bound | `run_feishu_production_gateway.py:76–78,211–216`, `production_history.py:88–132`, `public_history.py:11,14–68`. |
| Trade memory | Supplied `trade_memory.sqlite`, typically adjacent to workspace watchlist in `W/`, `R/` or Sandbox | Bridge memory owns/writes; authorized workspace reads. | Persistent private rule/disposition history | `trade_memory.py:15–26`, production gateway 85, S6 ingress 189, Relay 237. |
| Trade drafts | Adapter state `trade_drafts.sqlite` | Explicitly gated Hermes trade adapter owns, writes and reads. | Trade-restricted draft ledger, enabled runtime NOT_VERIFIED | `hermes_adapter.py:117–135,785,895`. |
| Trade execution store | Supplied trade state `bridge_trade_execution.sqlite` | Trade coordinator/store owns, writes and reads intent, transitions and results. | Trade-restricted durable store, excluded from ordinary runtime mapping | `trade_store.py:30–147,204–209`. |
| Wave 2 account capture | Explicit `root/wave2_account.sqlite` from scheduler helper | Gated legacy Wave 2 helper writes and reads through Layer 2 provider. Invocation in current deployment UNKNOWN. | Conditional private capture | `run_radar.py:1609`, `layer2_store.py:18–42`. |
| Wave 2 candidate events | Explicit `root/wave2_candidate_events.sqlite` | Gated legacy Wave 2 helper owns event bus append/claim. Invocation in current deployment UNKNOWN. | Conditional operational ledger | `run_radar.py:1659`, `event_bus.py:19–71`. |
| S9 strategy journal | Explicit protected root and caller-provided database path. Basename/deployment UNKNOWN | Strategy V2 writer and reader, conditional Radar S9 orchestration. | Authoritative if separately activated, gated | `strategy_journal_v2.py:84–148`, `run_radar.py:1048–1065,1800–1847`. |
| Sandbox market snapshot | Explicit Sandbox source root `decision.sqlite`; isolated staging target | Sandbox snapshot tool writes, Sandbox Relay read-only facade reads. | Derived/synthetic deployment support, isolated | `stage_sandbox_market_snapshot.py:44–78,138–152`, Relay 67–79. |
| Sandbox overview preview | Sandbox sender output root `sandbox-overview-preview.json` | Sandbox sender writes local preview, operator reads. | Derived fixture, sandbox-only | `send_sandbox_overview.py:171,192`. |
| Shared scan lock | `O/.operator.lock` and `R/.operator.lock`, also any explicit scan state | CLI/facade/Radar acquire, coordinating scanners. | Ephemeral synchronization with persistent inode, runtime-private | `cli.py:150–174`, `facade.py:300`, scheduler 1824. |
| Relay lock | `/run/quant-feishu-relay/azrael.lock` or explicit CLI argument | Relay opens/acquires, guarding single callback consumer. | Ephemeral synchronization | Relay unit 17–22; `run_feishu_long_connection.py:307–332`. |
| Unified callback socket | `/run/quant-feishu-unified/callback.sock` from unit; explicit CLI socket | Unified ingress binds, Hermes callback transport connects. | Ephemeral authenticated IPC | Unified unit 10–16; `run_feishu_unified_ingress.py:26–36,59–89`, `feishu_unified_ipc.py`. |
| Hermes Runs socket | Explicit endpoint defaults under credential contract; client references `connection.sock` | External Hermes Runs server owns, bridge native client connects. | Ephemeral IPC, service-scoped; actual external socket authority UNKNOWN | `hermes_runs_client.py:218–238`. |
| Hermes upgrade lock | Explicit protected upgrade root `.s5-upgrade.lock` | Local upgrader owns/acquires. | Ephemeral synchronization, install-only | `hermes_assets/local_upgrade.py:135–144`. |
| Service logs | systemd journal where specified/defaulted, not an application state file | Services emit, systemd journal owns, operator reads. | Operational, restricted; retention UNKNOWN | Radar unit 42–43, long-connection unit 42–43. |
| QA evidence | Explicit attempt dir `pytest.xml`, `pytest.log`, `non-loopback-attempt.log` | Offline QA runner/CI writes and reviewers read. | Test artifacts, outside runtime data | `scripts/qa/run_offline.sh:8–27`. |
| Hermes runtime proof challenge | Explicit protected probe directory `challenge.json` | Hermes checker and plugin exchange pinned attestation. | Expiring operational verification | `check_hermes_rc2.py:167–168,256–305`, Hermes plugin 20–35. |

Related configuration includes `O/config.json`, protected `O/feishu.json`, optional `O/s9-product.json`, strategy-selection config by explicit path, `C/owner-approved`, `C/owner-*.json`, `C/RELEASE_MANIFEST.json`, paired-sender config, scope files, and TLS certificate. Bootstrap prepares configuration only through its separate authorized flow. SQLite WAL, SHM and rollback journal sidecars follow their parent stores. `journal.db` and replay scratch paths in the CLI/adapter are explicit fixture/replay inputs. The scan established no independent production JSONL dataset. Dynamic data filenames outside the described path constructions are UNKNOWN.

## Research and Holdout

`NON_RUNTIME_ISOLATED` includes `final_holdout.sqlite` and `dev_research.sqlite` (research partition names in `partitions.py:26–28`), research-only caller-provided database paths including design-listed `research.sqlite` (filename/location UNKNOWN at this base), offline research registry/experiment stores `p3_experiments.sqlite` and `track_c_experiments.sqlite` (`track_c/evaluation.py:39–47`, `track_c/registry.py:10,52–83)), research archive/manifests/partition outputs and feature stores, trial accounting/ledgers, and the isolated `research_offline` rolling-cache namespace (`rolling_cache.py:22–34,386–403`). Research checkout and dataset locations were not inspected. Ordinary runtime path mapping requires only the live cache namespace. Source-unit fences are recorded below, and effective denial of each protected dataset outside those explicit fences is NOT_VERIFIED. An importable research wheel grants no store access or research eligibility.

## systemd filesystem matrix

All six service templates use `ProtectSystem=strict` and `PrivateTmp=yes`. RO below lists explicit RO paths and source-required RO paths available under the template's declared restrictions. RW lists explicit exceptions and systemd-managed writable directories. Denials list explicit namespace fences. A missing `InaccessiblePaths` entry is not evidence of denial. Root services, effective unit overrides, DAC, and mount policy were not examined.

| Service template | Declared RW | Declared RO and observed read consumers | Denied by checked-in template |
|---|---|---|---|
| `s6-radar/quant-s6-radar.service.in:15–30,42–43` | `O`, `R` (28); private temp | `C`, `/root/.quant-v080-venv` (27), timer file (18); application reads operator config/decision/evidence and Radar caches, and writes the operator/Radar paths above | `/root/.hermes`, `/root/workspace` (29) |
| `s6-radar/quant-s5-analysis.service.in:10–24` | `R` (20); private temp | Python venv, scripts, approval and release manifest under `C`; Injected Feishu analysis and Hermes Runs credentials (13–14) | `/root/.hermes`, `/root/workspace`, `O` (21) |
| `s6-radar/quant-s6-guardian.service.in:8–18` | `R` (16); private temp | venv, script and owner config (10), Guardian account cache and incident/tick files in `R`. Source can load an approved Feishu config if configured. | `/root/.hermes`, `/root/workspace`, `O` (17) |
| `s6-radar/quant-s6-feishu-ingress.service.in:7–18` | `R` (16); private temp | venv, script/owner config (9); source reads Operator decision/ACK data, configured TLS certificate and issued credentials (10–12); projected callback/review data in Radar root | `/root/.hermes`, `/root/workspace` (17); Operator remains under strict RO |
| `feishu-relay/quant-feishu-long-connection-relay.service.in:11–22,28–43` | Sandbox `S`, `/run/quant-feishu-relay` (17–18,38); private temp | `O`, sandbox config and credential source directory, `/opt/quant-feishu-relay` (37), Sandbox venv under `ProtectHome=read-only` (22,31). Sandbox facade reads its sourced decisions/history. | No explicit inaccessible subtree. `ProtectHome=read-only` (31); do not infer research denial. |
| `feishu-relay/quant-feishu-unified-ingress.service.in:7–20` | `/run/quant-feishu-unified`, `U` (10–13); private temp | `/opt/quant-feishu-unified` and config under `/etc/quant-feishu-unified` (16); configured Sandbox source snapshot is a separate root in the example | `ProtectHome=yes` (19); AF_UNIX sandbox path. Production gateway needs separate scoped coordination (`PRODUCTION_V611.md:29–34`). |

The timers have no filesystem grants. `s6-radar/quant-s5-analysis.timer.in:4`, `quant-s6-guardian.timer.in:4` and `quant-s6-radar.timer.in:5` condition dispatch on their respective approval/config paths. `quant-s6-radar-hermes.conf.in:1–3` adds the scoped Hermes credential without new state grants. An external Hermes gateway service has no tracked template in this tree. Its complete filesystem policy is UNKNOWN.

## Credential declarations

Linux service processes use the systemd `CREDENTIALS_DIRECTORY` projection for declared `LoadCredential` IDs. Source also has guarded paths for existing historical config and separately controlled Layer 2. The following are declarations only.

| Unit | Declared credential IDs |
|---|---|
| Analysis 13–14 | `quant-hermes-runs`, `quant-feishu-analysis`, sourced under `C/credentials`. |
| Radar optional Hermes drop-in 3 | `quant-hermes-runs` under `C/credentials`. Journal verifier reads `quant-radar-journal-verifier` from injected credentials if present. Its tracked base template has no corresponding declaration. The installed source is UNKNOWN. |
| S6 Feishu Ingress 10–12 | `quant-feishu-gateway-key`, `quant-feishu-action-key`, `quant-feishu-ingress-tls-key` under `C/credentials`. |
| Long Connection Relay 19–21 | `quant-feishu-app-identity` from Operator Feishu config; two Sandbox gateway/action names under the Sandbox credential source directory. |
| Unified Ingress 14–15 | Sandbox gateway/action credential names under the isolated Unified config credential directory. |
| Guardian and base Radar | No `LoadCredential` declaration in their tracked base unit. Guardian may load a separately approved Feishu config. |

Production callback credentials come from the injection directory in `run_feishu_production_gateway.py:67–73`; installed declaration and source paths are UNKNOWN. `run_feishu_long_connection.py:331,348` and `run_feishu_unified_ingress.py:31` supply the credential directory by argument/environment. `run_feishu_ingress.py:183,228–235` consumes injected gateway/action/TLS keys. `run_radar.py:1366,1501` binds optional consumers to the injection directory. `bootstrap_daily_use.py:285–306` records an independently authorized Layer 2 credential-path/pin contract. No credential contents were inspected. WSL2 has no tracked service unit or credential location at this base.

## Public history and checkpoint

- HistoryRefresher runs from production Gateway `service_workspace` (`run_feishu_production_gateway.py:211–216`). `production_history.py:24–83,88–132` validates homogeneous genuine publication evidence in `market_evidence.sqlite`, projects matching cards, and atomically publishes. Gateway chooses `O` or `W` at lines 76–78 based on V3 settings. FeishuSender uses the facade override then its state path (`feishu_sender.py:643,961`), Client05 and V3 share the bound projection assembler (`client05_interaction.py:205–236` and its call sites), and the Sandbox facade points at its own snapshot (`run_feishu_long_connection.py:52–79`). Separate staging tools write only Sandbox outputs. Phase 2 must pass a single shared field everywhere, keep one production writer, and resolve the Legacy location explicitly. The currently deployed absolute workspace and active effective consumer alignment are NOT_VERIFIED.
- `radar_journal.py:28–96,106–175,265–279` binds the checkpoint to the physical DB path, device/inode, size, ctime/mtime, complete database SHA-256, verifier source hashes for `reader.py`, `journal.py`, `model.py` and `radar_journal.py`, and the optional local HMAC verifier credential. SQLite sidecars prevent exact-file attestation. A missing/invalid checkpoint falls back to the canonical full audit before saving another checkpoint. Unsafe file identity prevents a checkpoint-based shortcut. A relocation, changed source identity, key rotation, or inode replacement can require an expected cold rebuild. The authoritative database and its provenance remain subject to canonical verification. `run_radar.py:1829–1834` wires the optional reader for the eligible B2 flow.

## Release compatibility and stale runbooks

- Current package metadata coordinates `1.3.0` across four wheels. Transport has no runtime dependency. Core depends on Transport. Bridge depends on Core and Transport. Research depends on Core and has a pytest test extra. The generator retains archived RC3 and G2/G25/V13 modes and checks source, pure wheels, wheel RECORD, installed payload/RECORD and provenance. `RELEASE_MANIFEST.json` uses `QUANT_S5_UNIFIED_RELEASE_V1`; no canonical `WHEEL_SHA256SUMS` generator existed at the base.
- `preflight_radar.py:680–721,966–1003` checks the four installed distribution versions and Bridge import version, then separately delegates approved payload verification to `run_radar.py:885–926`. That verifier requires the V1 envelope and verifies every supplied payload pin. A versioned package-set addition to the V1 envelope allows strict five-wheel preflight alongside the original four-wheel contract. Installed production state was not inspected. The separate `check_hermes_rc2.py:276` and `bootstrap_daily_use.py:101` consumers retain their existing workflow.
- `infrastructure/LINUX_VPS_MIGRATION_RUNBOOK.md:34,123` references absent tracked paths `deploy/linux-vps/bootstrap.sh` and `deploy/systemd/install-all-forward-services.sh`. Treat both instructions as stale. No substitute installation procedure was executed.

## Phase 1 reconciliation and Phase 2 order

The static findings permit an offline path API and release-contract extension. Legacy configuration must specify the historical roots directly, including the selected projection file. Deployed workspace, credential bindings and effective units remain UNKNOWN until separately authorized verification. The checked-in Sandbox unit and production access requirements differ, some templates lack explicit research fences, and Guardian-to-workspace incident alignment is unverified. Phase 1 requires no changes to those units, paths or callers.

1. Bind one Legacy path snapshot and one public-history field to HistoryRefresher, FeishuSender and both review consumers. Verify exact card/publication binding and startup behavior with both Advisory V3 settings.
2. Integrate Operator/Transport and Radar sibling paths as a group. Keep canonical integrity and lineage, isolate the live and offline cache lanes, and exercise expected cold checkpoint rebuilding.
3. Bind delivery, Guardian, ingress and Hermes roots to separate service access sets. Reconcile installed override evidence and protected workspace/research fences before planning a service change.
4. Extend deployment tooling, registry readiness and migrations only in their separately scoped phases.

## Path reference index at the authorized base

Line numbers refer to committed source at the base. The index preserves candidate locations for both literals and constructed paths, including tooling and research-only isolation references.

### `.github`

- `.github/workflows/ci.yml` lines 52, 76–77.

### `infrastructure/feishu-relay`

- `infrastructure/feishu-relay/apply_sdk_patch.py` lines 32.
- `infrastructure/feishu-relay/quant-feishu-long-connection-relay.service.in` lines 19–22, 37–38.
- `infrastructure/feishu-relay/quant-feishu-unified-ingress.service.in` lines 3, 14–16.
- `infrastructure/feishu-relay/relay.example.json` lines 8–11.
- `infrastructure/feishu-relay/run_feishu_long_connection.py` lines 29, 57, 64, 67, 70, 72, 79, 156, 176–177, 201–202, 205, 209, 216–217, 232–237, 256, 266, 273, 295, 308, 332, 336–337, 348, 350, 366–367, 380, 391, 410.
- `infrastructure/feishu-relay/run_feishu_production_gateway.py` lines 17–18, 42, 51–53, 56, 59, 67–68, 76, 80–85, 103, 120, 184–185, 187–188, 193, 197, 220.
- `infrastructure/feishu-relay/run_feishu_unified_ingress.py` lines 31, 34–35, 57, 64–68, 72–73, 79–80, 84–85, 97, 99.
- `infrastructure/feishu-relay/send_sandbox_overview.py` lines 22, 98, 100, 109, 111, 124–125, 127, 143–144, 148, 153–154, 171, 192–193, 224, 238.
- `infrastructure/feishu-relay/stage_sandbox_market_snapshot.py` lines 29, 41, 44, 72, 122–124, 127, 137–138, 140, 151.
- `infrastructure/feishu-relay/stage_sandbox_public_history.py` lines 14, 17–18, 34.
- `infrastructure/feishu-relay/stage_unified_fixtures.py` lines 13, 17, 32, 42, 47, 49–51, 53–55, 58–59, 77.
- `infrastructure/feishu-relay/unified.example.json` lines 8–10.

### `infrastructure/s6-radar`

- `infrastructure/s6-radar/bootstrap_daily_use.py` lines 18, 25–26, 35–36, 55, 63, 68, 107, 132, 169–170, 172–173, 175–177, 186, 191, 194–199, 209, 224–225, 274, 286–287, 309, 311, 341, 351, 362, 364–365, 385–386, 395–398.
- `infrastructure/s6-radar/cadence_policy.py` lines 96.
- `infrastructure/s6-radar/check_hermes_rc2.py` lines 30, 37–39, 60, 86, 96–97, 134, 146, 153, 167–168, 227, 280, 284–287, 318, 332, 347–348, 351, 388, 422, 516–517.
- `infrastructure/s6-radar/g2-feishu-ingress.example.json` lines 4–5, 7.
- `infrastructure/s6-radar/g2-guardian.example.json` lines 3, 5.
- `infrastructure/s6-radar/g2-layer2-readonly-approval.example.json` lines 11, 13.
- `infrastructure/s6-radar/horizon_advisory.py` lines 12, 78, 145, 153.
- `infrastructure/s6-radar/preflight_radar.py` lines 63, 105, 141, 144, 146, 149, 153, 163, 167, 331, 381, 402, 407, 409, 503, 513, 538, 543, 545, 565, 568, 570, 574, 576, 579, 600–601, 617, 687, 725, 880, 915–916, 944, 947, 949, 969, 992, 996–997, 1011, 1046–1047, 1068.
- `infrastructure/s6-radar/quant-s5-analysis.service.in` lines 5–6, 12–14, 20–21.
- `infrastructure/s6-radar/quant-s5-analysis.timer.in` lines 4.
- `infrastructure/s6-radar/quant-s6-feishu-ingress.service.in` lines 4, 9–12, 16–17.
- `infrastructure/s6-radar/quant-s6-guardian.service.in` lines 3–4, 10, 16–17.
- `infrastructure/s6-radar/quant-s6-guardian.timer.in` lines 4.
- `infrastructure/s6-radar/quant-s6-radar-hermes.conf.in` lines 3.
- `infrastructure/s6-radar/quant-s6-radar.service.in` lines 6–9, 17–18, 27–29.
- `infrastructure/s6-radar/quant-s6-radar.timer.in` lines 5.
- `infrastructure/s6-radar/run_analysis.py` lines 12, 16–18.
- `infrastructure/s6-radar/run_feishu_ingress.py` lines 21–22, 116, 119, 122, 134–135, 159–160, 173, 183, 186–189, 192, 197, 215, 221, 229, 236.
- `infrastructure/s6-radar/run_guardian.py` lines 66, 69, 81, 160, 162, 172–173, 177, 181.
- `infrastructure/s6-radar/run_radar.py` lines 26, 32–35, 43–44, 68–71, 141, 189, 213, 288–289, 302, 304, 307, 410, 474–475, 521, 526, 560, 716, 738, 755, 788, 819, 897–898, 915, 943, 984–985, 994, 1004, 1006, 1026, 1029, 1047, 1058, 1072, 1098, 1139, 1169, 1184, 1204, 1209, 1215, 1239, 1276, 1320, 1342, 1345, 1360, 1366, 1473, 1478, 1480, 1487–1488, 1490, 1501, 1505, 1509, 1585, 1609, 1626, 1659, 1710, 1736, 1755, 1767, 1792, 1800–1801, 1805, 1821–1822, 1824, 1827, 1829–1831, 1834, 1852, 1875, 1898, 1946, 1990, 1994–1995, 2022, 2028, 2044, 2054, 2080, 2102, 2151, 2182, 2246, 2270, 2275, 2288, 2309, 2366, 2384, 2393, 2397–2398, 2438.

### `packages/quant_agent_bridge`

- `packages/quant_agent_bridge/hermes_assets/local_install.py` lines 20, 22–24, 66–68, 105–106, 110, 138–139, 151, 156–157, 168–169, 175–176, 195–196, 198, 200, 202–203, 210–211, 222, 225, 239, 241, 245, 262, 277, 279.
- `packages/quant_agent_bridge/hermes_assets/local_upgrade.py` lines 28, 31–33, 38, 52, 70, 73, 129, 138, 146, 206–207, 209–211, 225, 267, 355, 370, 375, 405, 408.
- `packages/quant_agent_bridge/hermes_assets/plugins/quant-s5-daily-use/__init__.py` lines 93, 123, 125, 134, 148, 156, 167.
- `packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py` lines 20–21, 23, 35, 81, 109, 129, 168, 173, 200, 204, 206, 211–212, 384–385, 407.
- `packages/quant_agent_bridge/src/quant_agent_bridge/account_context_provider.py` lines 88, 109, 127.
- `packages/quant_agent_bridge/src/quant_agent_bridge/account_overlay.py` lines 580, 587, 785, 795.
- `packages/quant_agent_bridge/src/quant_agent_bridge/account_store.py` lines 31, 118, 137–138.
- `packages/quant_agent_bridge/src/quant_agent_bridge/advisory_v3.py` lines 147, 354–356, 360.
- `packages/quant_agent_bridge/src/quant_agent_bridge/ai_workspace.py` lines 19, 478.
- `packages/quant_agent_bridge/src/quant_agent_bridge/analysis_card.py` lines 16, 312.
- `packages/quant_agent_bridge/src/quant_agent_bridge/candidate_events.py` lines 10, 56, 137, 144, 148.
- `packages/quant_agent_bridge/src/quant_agent_bridge/cli.py` lines 12, 30–31, 210, 248–253, 310, 335, 359, 364, 369, 371.
- `packages/quant_agent_bridge/src/quant_agent_bridge/client05_cards.py` lines 145, 225, 596, 1023, 1114.
- `packages/quant_agent_bridge/src/quant_agent_bridge/client05_interaction.py` lines 53, 180, 182, 538, 909, 1055, 1136, 1264, 1271, 1284, 1509.
- `packages/quant_agent_bridge/src/quant_agent_bridge/context_reader.py` lines 1, 15, 370, 512, 654–655, 658, 675–676, 678, 696, 707, 744, 785.
- `packages/quant_agent_bridge/src/quant_agent_bridge/event_advisory.py` lines 740, 994, 1116.
- `packages/quant_agent_bridge/src/quant_agent_bridge/event_llm_gate.py` lines 191, 475.
- `packages/quant_agent_bridge/src/quant_agent_bridge/exit_math_view.py` lines 67, 82, 88, 103, 111, 116.
- `packages/quant_agent_bridge/src/quant_agent_bridge/facade.py` lines 15, 80–81, 231.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_card.py` lines 24, 262, 645.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_environment.py` lines 25.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_interaction.py` lines 17, 331, 356, 433, 629, 802, 880.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_sender.py` lines 27, 42–43, 151, 320, 349, 353, 355–356, 384, 388, 392, 395–396, 411, 485, 527, 530–531, 592, 602, 643, 725, 877, 961, 1060, 1192, 1244, 1340, 1348, 1397, 1404, 1430, 1455–1456, 1458, 1460, 1493.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_unified_ingress.py` lines 162.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_unified_ipc.py` lines 20, 118, 166.
- `packages/quant_agent_bridge/src/quant_agent_bridge/feishu_unified_pairing.py` lines 12.
- `packages/quant_agent_bridge/src/quant_agent_bridge/guardian_incidents.py` lines 31, 384–385.
- `packages/quant_agent_bridge/src/quant_agent_bridge/hermes_adapter.py` lines 19, 27, 31, 117, 565, 620, 623, 662, 784–785, 827, 894–895, 1039.
- `packages/quant_agent_bridge/src/quant_agent_bridge/hermes_runs_client.py` lines 80, 187, 190, 231, 339–340, 348, 376, 400, 422, 426, 449, 458.
- `packages/quant_agent_bridge/src/quant_agent_bridge/journal_cli.py` lines 1, 11, 133.
- `packages/quant_agent_bridge/src/quant_agent_bridge/manual_journal.py` lines 36, 298, 306–307, 309, 311–312, 314, 316, 319–321, 573, 868, 978.
- `packages/quant_agent_bridge/src/quant_agent_bridge/market_summary_view.py` lines 21–22, 416, 445, 494, 505, 874.
- `packages/quant_agent_bridge/src/quant_agent_bridge/mtf_regime_view.py` lines 246, 248, 526, 619.
- `packages/quant_agent_bridge/src/quant_agent_bridge/native_card_ui.py` lines 114.
- `packages/quant_agent_bridge/src/quant_agent_bridge/opportunity_watchlist.py` lines 17, 78.
- `packages/quant_agent_bridge/src/quant_agent_bridge/outbox.py` lines 20–23, 64–65, 296, 454, 714, 717, 805, 854.
- `packages/quant_agent_bridge/src/quant_agent_bridge/proactive_analysis.py` lines 19–20, 214, 219, 246.
- `packages/quant_agent_bridge/src/quant_agent_bridge/production_history.py` lines 26, 35, 67–68, 94, 100, 127, 132.
- `packages/quant_agent_bridge/src/quant_agent_bridge/production_public.py` lines 39.
- `packages/quant_agent_bridge/src/quant_agent_bridge/public_history.py` lines 11, 45, 83–84.
- `packages/quant_agent_bridge/src/quant_agent_bridge/read_projection.py` lines 56, 60.
- `packages/quant_agent_bridge/src/quant_agent_bridge/review_reconciliation.py` lines 212.
- `packages/quant_agent_bridge/src/quant_agent_bridge/s9_publication.py` lines 941, 1100, 1134–1135, 1158, 1188.
- `packages/quant_agent_bridge/src/quant_agent_bridge/stage8_facade.py` lines 64, 74.
- `packages/quant_agent_bridge/src/quant_agent_bridge/synthetic_fixtures.py` lines 125.
- `packages/quant_agent_bridge/src/quant_agent_bridge/trade_cards.py` lines 40.
- `packages/quant_agent_bridge/src/quant_agent_bridge/trade_coordinator.py` lines 167.
- `packages/quant_agent_bridge/src/quant_agent_bridge/trade_memory.py` lines 15, 53.
- `packages/quant_agent_bridge/src/quant_agent_bridge/trade_store.py` lines 4, 30, 158, 196–197.
- `packages/quant_agent_bridge/src/quant_agent_bridge/unified_opportunity_view.py` lines 130–131, 554, 641, 702, 1273, 1306, 1308, 1477.
- `packages/quant_agent_bridge/tools/generate_financial_trend_icons.py` lines 10, 22, 35, 40, 46, 49, 61.

### `packages/quant_core`

- `packages/quant_core/src/quant_core/account_context.py` lines 362.
- `packages/quant_core/src/quant_core/admission.py` lines 31, 41, 407.
- `packages/quant_core/src/quant_core/cli.py` lines 40, 42–43, 47, 49, 52, 57, 74, 76, 99, 101–102, 104, 113, 119, 129, 131, 141–142, 155, 157, 180, 188, 194, 246–247, 259–260, 283, 300, 317, 319, 329, 366, 381, 420, 423, 430, 432, 443–444, 447, 463–465, 467, 469–470, 474, 476–477, 485, 500, 521, 523–524, 544, 546, 548–549, 624, 626, 630, 638.
- `packages/quant_core/src/quant_core/collection_planner.py` lines 8.
- `packages/quant_core/src/quant_core/collector.py` lines 170.
- `packages/quant_core/src/quant_core/engine_v1.py` lines 62, 71.
- `packages/quant_core/src/quant_core/event_bus.py` lines 133, 154.
- `packages/quant_core/src/quant_core/exchange_history.py` lines 15, 186.
- `packages/quant_core/src/quant_core/journal.py` lines 45.
- `packages/quant_core/src/quant_core/market_context/__init__.py` lines 5.
- `packages/quant_core/src/quant_core/market_context/context.py` lines 542, 547, 559, 564.
- `packages/quant_core/src/quant_core/market_context/contracts.py` lines 4.
- `packages/quant_core/src/quant_core/market_context/orderflow_proxy.py` lines 93–94, 108, 166, 203, 211–212, 219–220, 226.
- `packages/quant_core/src/quant_core/market_context/primitives.py` lines 40–41, 62, 65.
- `packages/quant_core/src/quant_core/market_context/volume_profile.py` lines 173–174, 203.
- `packages/quant_core/src/quant_core/multi_horizon_strategies.py` lines 80.
- `packages/quant_core/src/quant_core/normalize.py` lines 100.
- `packages/quant_core/src/quant_core/observability_views.py` lines 19.
- `packages/quant_core/src/quant_core/opportunity_scoring_v2.py` lines 1475–1476, 1501–1502, 1546–1547, 1559, 1563, 1578, 1580, 1588, 1616–1617, 1628, 1645, 1700, 1709–1710, 1930.
- `packages/quant_core/src/quant_core/opportunity_triage.py` lines 231–232, 235, 258, 269, 498, 510.
- `packages/quant_core/src/quant_core/portfolio_risk.py` lines 797, 908, 912, 915–917, 920, 923, 937–938, 963, 973, 975.
- `packages/quant_core/src/quant_core/position_guardian.py` lines 333–334, 515.
- `packages/quant_core/src/quant_core/prospective_scorecard.py` lines 224, 272, 287, 295, 317, 440, 457, 576–577.
- `packages/quant_core/src/quant_core/radar_journal.py` lines 28, 45, 68, 86, 88, 106–107, 132, 134, 266, 269, 273, 279.
- `packages/quant_core/src/quant_core/radar_runtime.py` lines 13, 24, 59, 63.
- `packages/quant_core/src/quant_core/radar_snapshot.py` lines 5, 57, 72, 76, 539, 803, 805, 873, 949, 955, 957, 959, 963, 997, 1015, 1018, 1025, 1034.
- `packages/quant_core/src/quant_core/reader.py` lines 17.
- `packages/quant_core/src/quant_core/regime_router_v2.py` lines 106, 114, 198, 200–201.
- `packages/quant_core/src/quant_core/regime_router_v3.py` lines 782, 791–792, 858, 863, 867–868, 872–874, 876, 1052–1054, 1069, 1071, 1076–1077, 1082, 1271–1272.
- `packages/quant_core/src/quant_core/review_storage.py` lines 17, 32.
- `packages/quant_core/src/quant_core/risk_v1.py` lines 28, 66, 142, 153, 166, 178, 193–194, 202, 219, 225.
- `packages/quant_core/src/quant_core/rolling_cache.py` lines 58–61, 63–64, 386, 388, 397, 401, 484, 525.
- `packages/quant_core/src/quant_core/runtime_telemetry.py` lines 77, 141, 172, 185.
- `packages/quant_core/src/quant_core/strategy_b2_adapter.py` lines 4–5, 66, 73, 121, 132, 161, 190, 303.
- `packages/quant_core/src/quant_core/strategy_journal_v2.py` lines 5, 64–67, 70, 72, 229, 231, 259, 343, 1110–1112, 1114, 1117, 1136, 1156, 1163, 1165–1166, 1169, 1288, 1379.
- `packages/quant_core/src/quant_core/strategy_runtime.py` lines 20, 53–54, 234, 244, 377, 642, 653, 712, 1058, 1270, 1346–1347, 1379, 1384, 1389, 1446, 1750, 1984, 2054, 2162, 2164, 2181, 2327, 2331, 2373, 2378, 2415, 2822.
- `packages/quant_core/src/quant_core/strategy_selection.py` lines 220, 251, 331, 1300, 1410, 1488, 1523, 1535, 1576, 1632, 1845.
- `packages/quant_core/src/quant_core/strategy_v1.py` lines 39–40, 50, 52, 129–130, 132, 144–145, 204.
- `packages/quant_core/src/quant_core/trade_planner.py` lines 109, 121, 526, 533, 539, 635, 637, 654, 829.

### `packages/quant_research`

- `packages/quant_research/src/quant_research/_common.py` lines 99–100.
- `packages/quant_research/src/quant_research/attribution_diagnostics.py` lines 186, 193, 197–198, 464, 566, 599, 630, 633, 658, 670, 677–679, 699, 839, 884, 1027, 1048, 1052, 1058.
- `packages/quant_research/src/quant_research/baseline_b2.py` lines 31.
- `packages/quant_research/src/quant_research/causal.py` lines 13–14, 28, 30, 46.
- `packages/quant_research/src/quant_research/cli.py` lines 125, 145, 239, 241, 244–245, 281–282.
- `packages/quant_research/src/quant_research/costs.py` lines 71.
- `packages/quant_research/src/quant_research/dev_sqlite_projector.py` lines 138, 265, 344, 359.
- `packages/quant_research/src/quant_research/downloader.py` lines 23, 55–56, 77, 83–84, 151, 186, 188–189, 278–279.
- `packages/quant_research/src/quant_research/exit_attribution.py` lines 51–52, 191, 208.
- `packages/quant_research/src/quant_research/exit_contract.py` lines 208–209.
- `packages/quant_research/src/quant_research/exit_study_v2.py` lines 80–81, 230, 385–386.
- `packages/quant_research/src/quant_research/exp0_admission.py` lines 38, 251.
- `packages/quant_research/src/quant_research/historical.py` lines 16, 18.
- `packages/quant_research/src/quant_research/ingestion.py` lines 92, 113, 256.
- `packages/quant_research/src/quant_research/metrics.py` lines 27, 78, 100, 115–116, 167–168, 187, 211, 224, 343, 366, 374, 377–380, 395, 403, 405, 461, 463, 482.
- `packages/quant_research/src/quant_research/multi_horizon_replay.py` lines 730, 734, 741, 815, 890, 910, 914.
- `packages/quant_research/src/quant_research/partitions.py` lines 26–28, 33, 92, 97, 100, 102, 104, 106–107, 122, 124.
- `packages/quant_research/src/quant_research/registry.py` lines 52, 83.
- `packages/quant_research/src/quant_research/report.py` lines 278, 286.
- `packages/quant_research/src/quant_research/simple_baseline.py` lines 135–136, 145, 254–255, 450–451.
- `packages/quant_research/src/quant_research/simulator.py` lines 235, 576, 590, 592.
- `packages/quant_research/src/quant_research/track_a/__init__.py` lines 93, 252, 259, 267.
- `packages/quant_research/src/quant_research/track_a/evaluation.py` lines 31, 92–93, 96, 409–410, 412, 426–427, 526–527.
- `packages/quant_research/src/quant_research/track_a/gates.py` lines 160.
- `packages/quant_research/src/quant_research/track_b/entry.py` lines 31–32.
- `packages/quant_research/src/quant_research/track_b/evaluation.py` lines 63, 81, 96, 109, 296, 304–308, 318, 321, 323, 325, 339–340, 408.
- `packages/quant_research/src/quant_research/track_b/exit.py` lines 91.
- `packages/quant_research/src/quant_research/track_b/factors.py` lines 88–90, 92.
- `packages/quant_research/src/quant_research/track_b/primitives.py` lines 62–63, 84, 87, 131, 192.
- `packages/quant_research/src/quant_research/track_c/evaluation.py` lines 40–42, 44, 46–47, 75–76, 86–87, 111, 136–137, 344–345.
- `packages/quant_research/src/quant_research/track_c/exit.py` lines 37, 40–41.
- `packages/quant_research/src/quant_research/track_c/factors.py` lines 110.
- `packages/quant_research/src/quant_research/track_c/primitives.py` lines 161–162, 186.
- `packages/quant_research/src/quant_research/track_c/radar.py` lines 66, 69.
- `packages/quant_research/src/quant_research/track_c/registry.py` lines 10, 36.

### `packages/quant_transport`

- `packages/quant_transport/src/quant_transport/budget.py` lines 54, 59, 91.
- `packages/quant_transport/src/quant_transport/http_entity.py` lines 71, 84, 87.
- `packages/quant_transport/src/quant_transport/layer2.py` lines 42, 45, 53, 116, 131, 141, 159, 187, 197, 218, 310, 493, 605–606, 638, 653.
- `packages/quant_transport/src/quant_transport/layer2_store.py` lines 42, 61.
- `packages/quant_transport/src/quant_transport/scope.py` lines 57, 97, 204, 222, 248.
- `packages/quant_transport/src/quant_transport/trade_fixture.py` lines 254.
- `packages/quant_transport/src/quant_transport/transport_v3.py` lines 79, 84, 112, 119, 206–207, 223, 294.

### `scripts`

- `scripts/qa/generate_release_manifest.py` lines 42, 66–67, 83, 198, 201, 203, 205, 210, 214, 216, 227, 279, 299, 335, 358.
- `scripts/qa/run_offline.sh` lines 7, 12, 19, 25.
