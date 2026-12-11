# Runtime Foundation — Phase 1

The standalone `quant-runtime` 1.3.0 distribution provides infrastructure paths only.
It neither grants feature authority nor opens business stores. No existing caller
has been migrated in this phase.

## API and profile contract

Use `RuntimeConfig.from_mapping(document)` or `RuntimeConfig.from_file(path)`,
then `RuntimePaths.from_config(config, environ=...)`. The environment mapping
defaults to the process environment. The returned path objects are immutable;
resolution is lexical and does not create or read files. Call `validate()` for
read-only directory/file metadata validation, or `validate(require_existing=True)`
for provisioned directory checks. This is not a data readiness or permission
grant. Standard/WSL2 `ensure_layout(root=existing_root)` explicitly creates
managed directories, never data files, credentials or release symlinks. Legacy
layout is never provisioned by this API.

Example standard configuration:

```json
{"schema":"QUANT_RUNTIME_CONFIG_V1","profile":"linux_standard","environment":"production","paths":{},"credentials_mode":"systemd_load_credential"}
```

Standard root defaults to /, with application /opt/quant, config /etc/quant,
persistent subdirectories operator/radar/workspace/delivery under /var/lib/quant,
cache /var/cache/quant/rolling, logs /var/log/quant and locks/sockets under
/run/quant. A normalized absolute paths.root override supports staged fixtures.
The release installer will provision current and its venv separately.

WSL2 uses profile wsl2, paths {}, and credentials_mode private_directory.
HOME must be explicit in the environment. XDG_CONFIG_HOME, XDG_DATA_HOME,
XDG_CACHE_HOME, XDG_STATE_HOME and XDG_RUNTIME_DIR are supported, with standard
user-home defaults and an XDG state run-directory fallback. Credentials resolve
to the config credentials directory; provisioning remains separate and an
existing directory must be owner-only. Linux and Legacy use only
CREDENTIALS_DIRECTORY for injected credentials, with None when not supplied.

Legacy uses profile legacy and credentials_mode systemd_load_credential.
Its paths object must explicitly specify app, config, operator, radar, workspace,
delivery, cache, logs, run, python_env and public_history. No HOME fallback.
The only allowed historical shared roots are app=config, delivery=operator or
delivery=workspace, and the exact nested live rolling-cache layout. A single
public_history_4h.json path is selected explicitly; no feature-conditioned
fallback or dual write. The current deployed value remains to be reconciled
in Phase 2. Legacy lock/socket subpaths are not fabricated.

## Release contract

Existing RC3/G2/G25/V13 generation modes are unchanged. New
`generate_release_manifest.py --runtime-foundation` uses the existing V1
envelope with release profile `V15_CORE_4PKG_SINGLE_HEAD` and integer
`distribution_set_version=3`. It requires the four Core Base wheels and
installed distribution identities, verifies source and RECORD
provenance, and emits a sibling WHEEL_SHA256SUMS with a digest in the manifest.
The existing Radar verifier checks the supplied installed payload pins.
New preflight additionally validates the versioned package set and probes
quant-runtime distribution/import version. Legacy manifests remain on the
four-wheel path. An installed release still requires matching scripts and its
original approval pin: an old manifest cannot attest modified preflight bytes.

No production manifest has been replaced. Runtime callers, service access
policies, data/schema registries and migration tooling remain later work.

## Hermes v1.0.0 Olympus Extension & Unified Release CLI

`RuntimeConfig` accepts an optional `hermes` block (`install_root`, `releases`,
`home`, `plugins`, `callback_socket`, `runs_port`, `systemd_unit`) that keeps
both the installation entry point (`install_root` symlink) and persistent data
root (`home`) independent of Hermes release versions, while preserving the
protected-namespace fence for QUANT business stores.

Unified one-click deploy / upgrade / rollback CLI:

```bash
python3 infrastructure/runtime-foundation/hermes_release.py preflight --config /etc/quant/runtime.json
python3 infrastructure/runtime-foundation/hermes_release.py upgrade --config /etc/quant/runtime.json --source-dir <staged_tree> --release-id hermes-agent-1.0.0 --health-cmd "<probe>"
python3 infrastructure/runtime-foundation/hermes_release.py rollback --config /etc/quant/runtime.json
```
