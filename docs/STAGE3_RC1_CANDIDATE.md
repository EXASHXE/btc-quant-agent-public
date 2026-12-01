# QUANT v1.0-rc1 candidate guide

## Release notes

- The four distributions use version `1.0.0rc1`. The bridge declares both direct dependencies, Core and Transport. The root project file configures workspace tools.
- The 314-test regression suite runs from a standalone checkout. The B1 and H1 compatibility fixtures and the B2 adapter live under `tests/fixtures/v080_oracle/`. The B2 compatibility imports resolve to the installed Core kernels. The SQLite fixture is a byte-for-byte copy of the accepted B1 demo.
- The four frozen B2 V1 kernel files are byte-identical to integrated P3C. Stage 2 closed as `NO_CANDIDATE_BEATS_B2_V1`. The candidate retains the current B2 strategy and the sealed final holdout. Recurring scans remain disabled.
- PUBLIC_MARKET uses allowlisted unsigned GETs with the existing application gates. Account access and trade execution are absent. Market card status is advisory and account context stays separate.

## Offline installation and validation

Use Python 3.11 or newer on Linux or WSL. Prepare a local toolchain wheelhouse with setuptools 65 or newer, wheel, pytest 8 or 9, and their dependencies. Set `bootstrap` to its absolute path, then run from the candidate checkout.

```bash
candidate_env=$(mktemp -d /tmp/quant-rc1-venv.XXXXXXXX)
python3 -m venv "$candidate_env"
source "$candidate_env/bin/activate"
export PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1
python -m pip install --find-links "$bootstrap" 'setuptools>=65' wheel 'pytest>=8,<10'

python -m pip install --no-build-isolation --no-deps \
  -e packages/quant_transport -e packages/quant_core \
  -e packages/quant_agent_bridge -e packages/quant_research
python -m pip check
quant doctor
quant-bridge --help
quant-research --help
scripts/qa/run_offline.sh
```

For wheel validation, prepare a second fresh virtual environment and install the same local toolchain. From a clean candidate checkout, build or use the four candidate wheels. Run the same checks in the wheel environment.

```bash
wheel_dir=$(mktemp -d /tmp/quant-rc1-wheels.XXXXXXXX)
python -m pip wheel --no-build-isolation --no-deps --wheel-dir "$wheel_dir" \
  packages/quant_transport packages/quant_core packages/quant_agent_bridge packages/quant_research
python -m pip install --no-deps "$wheel_dir"/*.whl
python -m pip check
quant doctor
quant-bridge --help
quant-research --help
scripts/qa/run_offline.sh
```

The runner creates scratch space outside Git, activates the loopback audit for the suite and its Python children, and records a pytest log and JUnit XML. Expect 171 Phase 01, 56 Phase 02 and 87 Research tests. The fixture path is set by the root pytest configuration. The Phase 01 capability test needs permission to drop the process capability bounding set. On WSL with user namespaces enabled, a non-root operator can run `unshare --user --map-root-user -- scripts/qa/run_offline.sh`. Hosted CI provisions build and test tools separately and uses a privileged QA subprocess for this capability test.

## Operator upgrade after independent approval

Stage the four matching wheels into a separate operator candidate virtual environment and run the smoke checks. For replay, use the market and decision databases in a stable owner-only snapshot. Verify the originals have no SQLite sidecars before copying, then compare the original and snapshot SHA-256 digests before and after replay.

The journal binds card lineage to the absolute market database path. Keep that logical path when validating a snapshot. The following example assumes the recorded state path is `/root/.quant-v080`, `snapshot` is a restricted directory containing only the verified copies, and `candidate_env` names the isolated wheel environment. Run it locally as the authorized operator.

```bash
unshare --mount --propagation private -- bash -e -o pipefail -c '
  state=/root/.quant-v080
  mount -o bind,ro "$1" "$state"
  findmnt -n --mountpoint "$state" -o OPTIONS | grep -Eq "(^|,)ro(,|$)"
  "$2/bin/quant" replay --state "$state" --card-id "$3"
  "$2/bin/quant-bridge" query --state "$state" --kind replay --card-id "$3"
' bash "$snapshot" "$candidate_env" "$card_id"
```

Expect `REPLAY_MATCH` from both commands for a genuine card with its intact source publication. The commands verify the decision journal and recompute into an in-memory journal. The private mount exits with the subprocess. Keep the active environment and Hermes service in place during review.

After separate operator authorization, the Hermes source installer takes an explicit bridge wheel and staged venv. It reads the distribution version and metadata directory from the wheel, requires matching installed Core and Transport versions, and uses the unified QA report from `--qa-dir`. It records the managed files and backups in `HERMES_ROLLBACK_MANIFEST.json` under that QA directory. The installer uses the Hermes Python environment with `ruamel.yaml` available. The [v0.8.0 S5 guide](S5_HERMES_FEISHU_OPERATOR_GUIDE.md) records the historical installation.

## Legacy removal and recovery

- Tracked legacy root source and its signed client, historical `packages/v080/` source snapshots, obsolete root tests, Docker and environment scaffolding, legacy CI planning, operational scripts, configurations, tools and tool templates were removed from the candidate tree. Historical tracked evidence in those paths remains recoverable from the preservation ref and bundle. Non-Python production references now use the four package entry points and the unified runner.
- The oracle directories are test-only and are outside the distributable packages. Historical references in dated documentation and negative checks are retained.
- The local preservation branch `backup/v0.8.0-pre-stage3-20261125` points to P3C at `ad8866236cc07ca3fea66c649a117365bd4ce513`. The restricted off-repo archive holds a P3C bundle, its existing shallow boundaries, a source-tree export, reports and checksums. Research databases are preserved as opaque files. Historical workspaces and their untracked records are retained in place.

To stop using the candidate, return to the preserved runtime and keep the candidate branch for review. For a fresh baseline checkout, run this from the primary project checkout with an unused destination.

```bash
git worktree add --detach workspaces/p3c-recovery-20261125 backup/v0.8.0-pre-stage3-20261125
git -C workspaces/p3c-recovery-20261125 rev-parse HEAD
```

For recovery from the off-repo archive alone, verify its checksum inventory, initialize a new repository under a restricted directory, copy `source/p3c.shallow` to its `.git/shallow`, fetch the preservation ref from `source/p3c.bundle`, and check out `FETCH_HEAD` detached. The source tarball can also be extracted into a fresh directory for file recovery. A later authorized Hermes rollback uses the recorded install manifest and verified backups. Keep all operator SQLite databases outside source rollback.
