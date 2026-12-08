# RADAR-PERF-01: exact verified journal reuse

Scope: B2 recurring Radar only. The canonical reader, journal schema, strategy,
collector, S9 path, manual replay, existing market budgets and timing gates are
unchanged. This is an exact-byte snapshot cache, NOT cross-process incremental
append trust. Changed snapshots still receive one full canonical verification
before a new checkpoint is signed. The compact scheduler projection preserves
all card IDs, full latest card per symbol and all historical episode transition
fields consumed by proactive planning. It is not a full card API.

Default-off activation requires a separately provisioned 32-byte local verifier
credential (systemd LoadCredential name: quant-radar-journal-verifier). Never
reuse a Feishu/Hermes/venue/API credential. Protect the key and its provisioning
path; the key holder is trusted to attest canonical audits. Checkpoints bind
path, inode/generation, every database byte, verifier source hashes and HMAC.
Do not trust metadata alone, sign a hash from an unverified snapshot, or supply
a checkpoint to a strategy replay. The only writer is the verified reader.
A missing/invalid credential leaves the canonical path enabled; wrong/missing/
corrupt checkpoint causes a full audit. WAL/hot-journal and unexpected file
permissions do not receive exact-file attestations.

## Rollout requirements

After independent delta QA: pause only the Radar timer between cycles, never
interrupt an active scan; back up runtime, manifest, approval and unit files.
Normalize the live decision.sqlite to 0600 (current owner-only parent 0700;
file currently 0644). Provision a unique private verifier key, scope it to
Radar through a dedicated credential drop-in, install exact release wheels
and pinned scripts, migrate only authorized release hashes, and verify release
manifest and recurrence binding. Seed an exact checkpoint by running the
canonical verification outside the scheduling window, using the scoped key,
while the journal is quiescent. Do not copy a benchmark checkpoint or key.
Verify the configured credential is actually readable by the unit and child,
then resume normal cadence. Observe journal_prepare_ms, journal_checkpoint_mode,
scan timings, memory peaks, provider ACKs and same-symbol transitions. Do not
relax the 15–45s collection window. Do not manually repeat failed reservations.
AI worktree owns bridge/relay changes; this package does not touch them.

Rollback: stop the timer at an idle boundary; restore previous release/pins and
unit configuration; remove the optional verifier credential drop-in and ignore
the checkpoint. The canonical code path remains valid without this feature.
No journal schema/data migration, truncation or strategy state rewrite.

Known residual cost: every genuinely changed snapshot still performs a full
canonical audit after the write, and unrelated historical replay/bridge consumers
can still perform full audits. Exact-hash scanning is O(file bytes); it avoids
per-row Python reconstruction/hash/sort/deepcopy on the scheduling hot path.
A future append-proof or streaming verifier must preserve the same integrity
contract and is not claimed here.
