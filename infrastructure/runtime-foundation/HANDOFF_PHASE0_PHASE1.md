# Phase 0 + Phase 1 — implementation handoff

Task: PKG-V15-RUNTIME-FOUNDATION-PHASE0-1-20261209.
Design: V1.1 accepted for design by Neon.
Base: 678199d6b828a20ce3792975fbbecd40dc635bdb.
Implementation commit: 1f7a4570946b06131d28281c6aea812622505d2c.
Branch: feat/v15-runtime-foundation-phase0-1-20261209.

Status: IMPLEMENTED_OFFLINE_PENDING_INDEPENDENT_QA.
The first T3 Codex run (requested and reported GPT-6.2 Sol, High requested,
executed effort unreported) terminated due to usage limit. Owner then explicitly
requested direct remote execution without delegation. GPT-6.2 Sol WEB took over
the existing uncommitted worktree and completed the remaining implementation,
tests, and isolated wheel verification using the remote shell. No further
Worker task was dispatched. No independent acceptance is asserted.

## Delivered

- Static inventory: 236 source/config files, 1,404 candidate path-reference
  lines, 44 logical dataset/artifact rows, six services, three timers, one
  drop-in. Source evidence, not observed installed-state completeness.
- Standalone quant-runtime 1.3.0 wheel, standard-library-only, immutable
  infrastructure config/path API, Legacy/Linux/WSL2 profiles, explicit
  directory-only provisioning. Existing callers unchanged.
- Additive distribution_set_version=2 in the V1 release manifest; five-wheel
  source, wheel, RECORD and installed payload verification, checksums, and
  preflight. Existing four-wheel mode retained.
- CI build/install and AST/metadata dependency checks expanded for fifth
  distribution; no existing business package changed.

## Validation

101 selected tests passed, 102 deselected, 10.76s. The selected suite
included runtime path/config, manifest generation and package-set negatives,
dependency checks, Radar preflight and existing daily-use compatibility.
Initial 58 pass / 2 fail was corrected by using non-protected synthetic
Legacy directory names and explicitly setting the WSL credential fixture
permissions independent of umask. No audit guard was weakened.

New package, new test and generator Ruff checks passed. Existing preflight
and dependency-test lint findings are retained rather than introducing
unrelated changes; baseline comparison: seven plus one, no new findings.

Actual offline wheel build/install: five wheels. Canonical generation and
verification in separate pure venvs for both four- and five-wheel manifests;
both pip check and unchanged Radar installed payload verification passed.
All five checksums verified. Actual version probes pass for both supported
sets; four-wheel venv fails the required five-wheel probe.

Five-wheel manifest SHA256:
016c1900672f775b577da3c5ea7a74726bdf0da2a3f73c630fc35b2ff96c0550
Four-wheel manifest SHA256:
22f756f73af8914f43d0b335f65e8aa462a99f677b4ed2ea2533a68f840d7296

Both manifests pin the implementation commit above. This later handoff-only
commit does not alter any pinned release payload. Evidence archive has
separate exact manifest/install receipts, wheel hashes, test logs, lint
comparison, write set, resource logs and archive SHA256SUMS. Private artifact
paths are retained in the operator-local archive, not this document.

R5 Ordinary admitted with existing root-owned mode-0600 lock, matching
descriptor/path identity, sufficient memory (6,047,208 kB initial and
6,137,200 kB before final release validation), swap 3,951,192 kB and no
observed OOM. No non-loopback audit marker created.

## Boundaries and open items

No merge, push, live service mutation, credentials read, production database
operation, research trial, Holdout access or trade change. Existing main HEAD
was verified unchanged. Source-derived service restrictions are not equivalent
to verified installed restrictions. Some templates lack explicit research
fences, deployed workspace path is unknown, and old runbook scripts are
missing. Phase 2 must reconcile these before switching callers. An old
manifest cannot attest newly modified preflight bytes: legacy compatibility
was validated on a freshly generated four-wheel manifest for this candidate,
not by modifying the currently installed production release.

The full CI suite and independent cross-family QA were not run here. Source
pin tests unrelated to the touched files and historical external design
evidence were excluded, as were non-preflight Radar tests. Phase 2 is not
authorized by this handoff.
