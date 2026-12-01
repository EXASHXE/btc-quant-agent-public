# S6 Market Structure Radar

S6 provides personal market-structure observations for manual review. Its cards describe public market conditions at scan time. `EXECUTABLE` is a market-side advisory state. Strategy edge and expected returns remain unvalidated. Layer 2 account access and Layer 3 trade execution are excluded.

## Stage 4A staging

Keep [the service and timer templates](../infrastructure/s6-radar/) in the checkout. Installing either unit, creating `/etc/quant-s6-radar/owner-approved`, and running a live scan or delivery require explicit Stage 4B authorization. Leave `/etc/quant-s6-radar/owner-approved` absent during Stage 4A.

## S6-F01 & S6-F06: Structured Owner authorization & execution binding

Stage 4B replaces any bare marker file with a strict, schema-validated JSON authorization record at `/etc/quant-s6-radar/owner-approved` inside a root-owned mode-`0700` `/etc/quant-s6-radar/` directory. The file itself MUST be a root-owned regular file with no group/world write or execute bits (recommended `chown root:root` and `chmod 0600`). See [owner-approved.example.json](../infrastructure/s6-radar/owner-approved.example.json).

Required fields (all validated fail-closed by `run_radar.py` before scanning AND re-validated right before each card delivery attempt):

| Field | Requirement |
| --- | --- |
| `cadence` | `"4h"` or `"1h"`; must match `--expected-cadence` (`@CADENCE_KEY@`), the rendered timer `OnCalendar` (`@CADENCE_ONCALENDAR@`), and (for installed systemd timers) the live loaded `systemctl show` schedule |
| `approved_destination` | Non-secret Feishu channel/chat identifier (for example `oc_76abb4b61114d408b94248bd4d9e646a`; never `app_secret`, tokens, or credentials); passed via `--expected-receive-id` on every `quant-bridge send --live-feishu` call |
| `config_sha256` | Lowercase 64-hex SHA-256 matching `/root/.quant-v080/config.json` |
| `valid_from_utc` | UTC ISO-8601 timestamp (`Z` or `+00:00`), strictly earlier than `valid_until_utc` |
| `valid_until_utc` | UTC ISO-8601 expiry timestamp (`Z` or `+00:00`); bounded activation window |
| `revoked` | Strict JSON boolean `false` (`true` immediately halts all runs) |

Optional metadata fields allowed: `schema` (`"QUANT_S6_OWNER_APPROVAL_V1"`), `approved_by`, `approved_at_utc`, `note`. Unknown keys, duplicate keys, symlinks, non-root ownership, group/world-writable permissions, empty files, expired/future windows, `revoked: true`, hostile runtime env switches, cadence/timer mismatches, or `config_sha256` mismatches all fail closed before scanning.

### S6-F06 & S6-F08 runtime enforcement guarantees

1. **Effective cadence & strict calendar-only timer binding (`--expected-cadence`, `--timer-unit`, `--verify-systemd-timer`):**
   - `preflight_radar.py` and `run_radar.py` cross-check `approval.cadence`, the service `--expected-cadence` argument (`@CADENCE_KEY@`), and the timer unit's `[Timer]` section (`OnCalendar=@CADENCE_ONCALENDAR@`). A `"4h"` approval fails closed if invoked under a `"1h"` service/timer and vice versa.
   - **Strict calendar-only `[Timer]` contract (S6-F08):** Any extra or monotonic trigger directive inside `[Timer]` (`OnActiveSec`, `OnBootSec`, `OnStartupSec`, `OnUnitActiveSec`, `OnUnitInactiveSec`, `OnClockChange`, `OnTimezoneChange`, any other `On*` directive, multiple/reset `OnCalendar=` lines, or mismatched `Unit=`) and any adjacent systemd drop-in directory (`<timer_path>.d/`, e.g., `/etc/systemd/system/quant-s6-radar.timer.d/`) fail closed before scanning.
   - **Effective loaded systemd timer verification (S6-F08):** When `--verify-systemd-timer` is supplied (or automatically whenever `--timer-unit` points inside `/etc/systemd/system`, `/run/systemd/system`, `/usr/lib/systemd/system`, or `/lib/systemd/system`), `preflight_radar.py` and `run_radar.py` run read-only `systemctl show <unit> --property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,TimersCalendar,TimersMonotonic,Unit` and fail closed unless `LoadState=loaded`, `NeedDaemonReload=no`, `DropInPaths` is empty, `TimersMonotonic` is empty, `FragmentPath` matches the verified timer unit path, `Unit=quant-s6-radar.service`, and `TimersCalendar` resolves to the exact single approved `OnCalendar` schedule.
2. **Operational mode distinction:**
   - **Offline rendered-file verification (preflight-only, no systemd install required):** pass `--timer-unit /tmp/quant-s6-radar.timer` (without `--require-approval`) to `preflight_radar.py` to validate the rendered unit file and absence of adjacent `.d/` drop-ins offline. Calling `preflight_radar.py --require-approval` with `--timer-unit` but without `--verify-systemd-timer` fails closed (`SYSTEMD_TIMER_VERIFICATION_REQUIRED`) and never reports activation readiness.
   - **Manual bounded first field run without installed recurring timer:** pass `--expected-cadence <4h|1h> --manual-field-run` (mutually exclusive with `--timer-unit` and `--verify-systemd-timer`) when running manually before recurring timer activation.
   - **Installed oneshot service & recurring systemd timer mode:** `quant-s6-radar.service.in` passes `--expected-version 1.0.0rc2` to preflight. Both `preflight_radar.py` and `run_radar.py` receive `--expected-cadence @CADENCE_KEY@ --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer` to bind every run to the loaded timer state.
   - **Fail-closed live execution entrypoint (`run_radar.py` CLI & Python `run()`):** EVERY live invocation must explicitly specify either `--manual-field-run` (`manual_field_run=True`) or `--timer-unit <path> --verify-systemd-timer` (`timer_unit_path` + `verify_systemd_timer=True`). Omitting an explicit mode (`DIRECT_API_NO_MODE`), passing `--timer-unit` without `--verify-systemd-timer` (`OFFLINE_TIMER_LIVE_PATH`), or combining conflicting flags fails closed before scanning or sending.
3. **Actual Feishu destination binding (`--expected-receive-id`):** `run_radar.py` passes `--expected-receive-id <approved_destination>` to every `quant-bridge send --live-feishu` invocation. Inside `FeishuSender.send`, immediately after loading `feishu.json` and **before** any outbox claim, token fetch, or HTTP POST, `expected_receive_id` is compared against `config.receive_id` via `hmac.compare_digest`; any mismatch fails closed with `FEISHU_DESTINATION_MISMATCH`.
   - **Pending operator venv refresh prerequisite:** `/root/.quant-v080-venv` must be refreshed with all four accepted RC2 wheels (in a separate Owner-approved upgrade after acceptance and merge) before any Stage 4B field run so `/root/.quant-v080-venv/bin/quant-bridge` supports `--expected-receive-id`. `preflight_radar.py --require-approval` explicitly checks `quant-bridge send --help` and fails closed if `--expected-receive-id` is absent.
4. **Inter-stage re-validation (between scan and delivery):** Immediately prior to each of the 3 card deliveries, `run_radar.py` re-runs environment checks and `validate_approval(...)` (permissions, `revoked`, UTC window, `config_sha256`, timer unit + drop-ins + loaded systemd timer state if bound, and binding invariance against the initial approval). Revocation, expiry, timer reload drift, or `config.json` modification between scan and delivery halts fail-closed (`PartialDeliveryError`) without retrying or sending remaining cards.

To revoke immediately without removing the units, set `"revoked": true` in `/etc/quant-s6-radar/owner-approved` (or remove the file) and disable the timer (`sudo systemctl disable --now quant-s6-radar.timer`).

## S6-F02: Offline read-only preflight validator

Before generating `/etc/quant-s6-radar/owner-approved` or triggering `--yes`, run [preflight_radar.py](../infrastructure/s6-radar/preflight_radar.py) in isolated read-only mode:

```bash
# Stage 4A / pre-approval check (also prints exact config_sha256 for owner-approved):
/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/preflight_radar.py

# Stage 4A rendered-template offline timer check (without installing systemd units):
/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/preflight_radar.py \
  --expected-version 1.0.0rc2 --expected-cadence 4h --timer-unit /tmp/quant-s6-radar.timer

# Stage 4B check for manual bounded first field run (before recurring timer installation):
/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/preflight_radar.py \
  --require-approval --expected-version 1.0.0rc2 --expected-cadence 4h --manual-field-run

# Stage 4B check once /etc/quant-s6-radar/owner-approved and systemd units are installed & reloaded:
/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/preflight_radar.py \
  --require-approval --expected-version 1.0.0rc2 --expected-cadence 4h --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer
```

`preflight_radar.py` never mutates SQLite (all DB checks open `?mode=ro` with `PRAGMA query_only=ON`), never runs `--live` or `--yes`, and never reads secrets (`/root/.quant-v080/feishu.json`, `/root/.hermes/.env`, `/root/.hermes/auth.json`). It verifies:

1. **Personal scan config** (`/root/.quant-v080/config.json`): permissions (`0600` inside `0700` dir), strict schema, transport profile, funding debit policy, rolling/scan caps, and `config_sha256`.
2. **Budget & headroom state** (`market_evidence.sqlite`, `decision.sqlite`, `bridge_outbox.sqlite`, and any `archived-evidence-*.sqlite`): no SQLite sidecars left behind while idle, genuine `PERSONAL_TRANSPORT_V3` lineage, no `STICKY_VENUE_STOP`, no active `VENUE_COOLDOWN`, sufficient 60-second rolling/venue headroom above `headroom_weight`, and zero unresolved `ATTEMPTED` / `UNKNOWN_DELIVERY` rows in `bridge_outbox.sqlite`.
3. **Layer 1 read-only scope & bridge destination-binding capability**: runs `quant doctor` and offline rehearsal `quant scan --stage S3_PLAN_A`, verifying `retry=0`, `attempts=0`, and all 39 planned requests stay inside the 10-route Layer 1 unsigned GET allowlist; checks `quant-bridge send --help` for `--expected-receive-id` (warning in Stage 4A, failing closed when `--require-approval` is active).
4. **RC2 CLI versions**: verifies `quant-transport`, `quant-core`, `quant-agent-bridge`, and `quant-research` inside `/root/.quant-v080-venv` all report `1.0.0rc2`.
5. **Owner approval, execution mode, & effective timer binding** (when present or `--require-approval` is passed): validates `/etc/quant-s6-radar/owner-approved` against `config_sha256`, current UTC clock, `--expected-cadence`, `--manual-field-run` vs `--timer-unit`, strict calendar-only `[Timer]` / drop-in absence, and loaded `systemctl show` timer state when `--verify-systemd-timer` (or an installed unit path) is active.

## S6-F04 & S6-F07: Read-only Hermes RC2 runtime check & gateway restart window

After a separately authorized RC2 venv refresh, inspect the running gateway read-only to check for stale module risk. The check can run without a restart.

```bash
/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/check_hermes_rc2.py
```

`check_hermes_rc2.py` inspects `systemctl show hermes-gateway.service`, `/proc/<MainPID>/stat` start time vs `/root/.quant-v080-venv` package mtimes, `/root/.hermes/plugins/quant-s5/quant_lib/*` symlinks, `plugin.yaml`, and PEP 552 `.cpython-*.pyc` header metadata. Read-only filesystem and process heuristics **never** infer in-process module proof:

| `status` | `rc2_runtime_confirmed` | `restart_required` | Exit | Meaning |
| --- | --- | --- | --- | --- |
| `NON_RC2_ON_DISK` | `false` | `false` | `2` | On-disk venv distributions do not match `1.0.0rc2` |
| `SYMLINK_MISMATCH` | `false` | `false` | `2` | `quant_lib/*` symlinks are missing or point outside the target venv |
| `SERVICE_INACTIVE` | `false` | `false` | `2` | `hermes-gateway.service` is not active with a running `MainPID` |
| `STALE_PRE_RC2_RISK` | `false` | `true` | `2` | Process started before venv upgrade or pre-upgrade `.pyc` mismatch detected; Owner-approved restart required |
| `RUNTIME_UNVERIFIED` | `false` | `false` | `2` | No stale risk observed (or timestamps missing), but read-only heuristics do not prove in-process Python imports |
| `RC2_RUNTIME_CONFIRMED` | `true` | `false` | `0` | Reserved strictly for explicit verified in-process probe evidence for `MainPID` |

- **Historical RC1 observation (2026-11-26)**: `hermes-gateway.service` started at `2026-11-25 01:33:50 HKT` (`MainPID=1270815`), prior to the `2026-11-26 00:06:36 HKT` RC1 venv upgrade (`quant_lib/*` symlinks resolve to the `1.0.0rc1` venv, while `plugin.yaml` declares `"0.8.0"` and `.cpython-314.pyc` headers match the pre-upgrade `0.8.0` files). `check_hermes_rc1.py` reports `STALE_PRE_RC1_RISK` (`restart_required=true`, `rc1_runtime_confirmed=false`, exit `2`).
- **Owner-approved gateway restart window procedure**:
  1. Schedule a quiet Owner-approved window when no Feishu operator interaction or S6 run is active.
  2. Verify `/root/.quant-v080-venv/bin/quant doctor` and `preflight_radar.py` pass before touching the gateway.
  3. Restart the gateway manually as Owner:
     ```bash
     sudo systemctl restart hermes-gateway.service
     systemctl is-active hermes-gateway.service
     ```
  4. Re-run `check_hermes_rc2.py`: confirm `status` clears from `STALE_PRE_RC2_RISK` to `RUNTIME_UNVERIFIED` (`restart_required=false`, `rc2_runtime_confirmed=false`, exit `2`) — on-disk heuristics alone cannot prove in-process Python imports unless an explicit verified in-process probe confirms `RC2_RUNTIME_CONFIRMED`.
  5. If the Feishu group continues an old conversation context, send `/new` in Feishu and verify live tool behavior in the Owner's test message before resuming normal operation (note: updating `plugin.yaml` from `"0.8.0"` to `"1.0.0rc2"` is cosmetic metadata unless a separate `local_install.py` reinstall is scheduled).

## S6-F05: Stage 4B rendering, systemd sandbox, & bounded first field run checklist

### Paired cadence rendering & unit installation

After the Owner approves activation, render **both** `quant-s6-radar.service.in` and `quant-s6-radar.timer.in` together from a single `CADENCE_KEY` choice so `@CADENCE_KEY@` and `@CADENCE_ONCALENDAR@` stay locked 1:1 (UTC):

| Owner choice (`@CADENCE_KEY@`) | `@CADENCE_ONCALENDAR@` value |
| --- | --- |
| `4h` | `*-*-* 00/4:05:00 UTC` |
| `1h` | `*-*-* *:05:00 UTC` |

```bash
# Example single-variable render (replace CADENCE_KEY=4h with 1h if Owner picks 1h):
CADENCE_KEY=4h
CADENCE_ONCALENDAR=$([ "$CADENCE_KEY" = "4h" ] && echo "*-*-* 00/4:05:00 UTC" || echo "*-*-* *:05:00 UTC")
sed -e "s|@CADENCE_KEY@|$CADENCE_KEY|g" -e "s|@CADENCE_ONCALENDAR@|$CADENCE_ONCALENDAR|g" \
  infrastructure/s6-radar/quant-s6-radar.service.in > /tmp/quant-s6-radar.service
sed -e "s|@CADENCE_KEY@|$CADENCE_KEY|g" -e "s|@CADENCE_ONCALENDAR@|$CADENCE_ONCALENDAR|g" \
  infrastructure/s6-radar/quant-s6-radar.timer.in > /tmp/quant-s6-radar.timer
systemd-analyze verify /tmp/quant-s6-radar.service /tmp/quant-s6-radar.timer
```

Stage `/etc/quant-s6-radar/` (`chmod 0700`, `chown root:root`) containing `run_radar.py`, `preflight_radar.py`, and the Owner-signed `owner-approved` JSON (`chmod 0600`). Install the verified units to `/etc/systemd/system/` and run `sudo systemctl daemon-reload`.

### Systemd sandbox & partial-delivery guarantees

- **Systemd hardening**: `quant-s6-radar.service.in` enforces `Type=oneshot`, `Restart=no`, `UMask=0077`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ReadOnlyPaths=/etc/quant-s6-radar /root/.quant-v080-venv`, `ReadWritePaths=/root/.quant-v080`, `InaccessiblePaths=/root/.hermes /root/workspace`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectKernelLogs=yes`, `ProtectControlGroups=yes`, `ProtectClock=yes`, `LockPersonality=yes`, `RestrictRealtime=yes`, `RestrictSUIDSGID=yes`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, and empty `CapabilityBoundingSet=`. (`ProtectHome=yes` is intentionally omitted because `User=root`'s home directory `/root` hosts `/root/.quant-v080` and `/root/.quant-v080-venv`; `/root/.hermes` and `/root/workspace` are explicitly isolated via `InaccessiblePaths`.)
- **Pre-execution & timer discipline**: `ExecStartPre` executes `preflight_radar.py --require-approval --expected-version 1.0.0rc2 --expected-cadence @CADENCE_KEY@ --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer` before `run_radar.py` runs with the same binding flags. Both units guard on `ConditionPathExists=/etc/quant-s6-radar/owner-approved`. The timer sets `Persistent=false` and `RandomizedDelaySec=0` so missed runs are skipped rather than bunched, and both preflight and runtime fail closed on any monotonic/extra timer directive, adjacent `.d/` drop-in, `NeedDaemonReload=yes`, or live loaded timer drift.
- **Scan & partial-delivery fail-closed contract**: Each scan runs `retry=0` over `BTCUSDT`, `ETHUSDT`, and `SOLUSDT`. HTTP 403/418/451 produce a persistent halt; HTTP 429 records a bounded cooldown. A failed scan delivers zero cards. During delivery, `run_radar.py` re-validates approval/config state before each card, passes `--expected-receive-id`, and halts immediately (`PartialDeliveryError`) on the first unacknowledged or failing card without retrying or attempting remaining cards, logging exact `delivered`, `failed`, and `unattempted` card IDs. Inspect `bridge_outbox.sqlite` and `journalctl -u quant-s6-radar.service` before taking manual action; never clear `bridge_outbox.sqlite`.

### Bounded first field run checklist

Execute these steps strictly in order during the Owner-approved Stage 4B activation window:

1. **Verify venv wheel refresh, Hermes restart status, & preflight readiness**:
   - Confirm `/root/.quant-v080-venv` has been refreshed with the accepted `quant-agent-bridge` wheel (`--expected-receive-id` supported).
   - Confirm `check_hermes_rc2.py` no longer reports `STALE_PRE_RC2_RISK` (after Owner-approved gateway restart, read-only status is `RUNTIME_UNVERIFIED` or `RC2_RUNTIME_CONFIRMED` with `restart_required=false`).
   - Confirm `preflight_radar.py --require-approval --expected-version 1.0.0rc2 --expected-cadence <cadence> --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer` (or `--manual-field-run` before installing the timer unit) exits `0` (`ok: true`) with matching `config_sha256`, matching timer schedule, valid UTC window, and `revoked: false`.
2. **Confirm timer stays disabled before first field trial**: Verify `systemctl is-enabled quant-s6-radar.timer` is `disabled` (do **not** enable or start the timer yet).
3. **Run ONE bounded manual oneshot execution**:
   ```bash
   sudo systemctl start quant-s6-radar.service
   ```
4. **Inspect unit logs & delivery receipts**:
   ```bash
   sudo journalctl -u quant-s6-radar.service -n 100 --no-pager
   ```
   Confirm `ExecStartPre` passed, 3 distinct genuine `card_id`s were evaluated, and all 3 printed `SENT` (or `ALREADY_SENT`).
5. **Post-run read-only state & Feishu verification**:
   - Confirm 3 advisory cards arrived in the approved Feishu channel (`approved_destination`).
   - Re-run `/root/.quant-v080-venv/bin/python -I -B infrastructure/s6-radar/preflight_radar.py --require-approval --expected-version 1.0.0rc2 --expected-cadence <cadence> --timer-unit /etc/systemd/system/quant-s6-radar.timer --verify-systemd-timer` read-only to confirm `bridge_outbox.sqlite` has zero `ATTEMPTED` / `UNKNOWN_DELIVERY` entries and `market_evidence.sqlite` has healthy headroom with no sticky stop or cooldown.
6. **Go / No-Go timer activation**: Only after Steps 1–5 succeed cleanly, enable the scheduled timer:
   ```bash
   sudo systemctl enable --now quant-s6-radar.timer
   systemctl list-timers quant-s6-radar.timer
   ```
7. **Immediate halt / rollback trigger**: On any unexpected Feishu formatting defect, partial delivery (`PartialDeliveryError`), or venue HTTP 403/418/429/451, immediately run `sudo systemctl disable --now quant-s6-radar.timer` and set `"revoked": true` in `/etc/quant-s6-radar/owner-approved`.

## S6-F03: Recoverable staged venv rollback (non-atomic swap & interruption recovery)

> **Swap semantics**: The two-`mv` sequence below (`mv -T "$venv" "$rollback/rc2"` followed by `mv -T "$rollback/restored" "$venv"`) is a **recoverable staged swap, NOT an atomic filesystem exchange** (standard `mv` does not issue `renameat2(RENAME_EXCHANGE)`). There is a brief window between the two `mv` calls during which `/root/.quant-v080-venv` is absent while both directories reside inside `/root/.quant-stage4a-rollback.*`.

### 1. Pre-swap pause procedure (mandatory)

Before running the swap, quiesce all QUANT consumers so no process opens or executes inside `/root/.quant-v080-venv` mid-swap:

1. Stop and disable any active S6 timer and confirm no oneshot scan is running:
   ```bash
   sudo systemctl disable --now quant-s6-radar.timer || true
   systemctl is-active quant-s6-radar.service || true
   ```
2. Verify no process holds `/root/.quant-v080/.operator.lock` (or `fuser /root/.quant-v080/.operator.lock` shows empty).
3. Pause Hermes QUANT tool usage (and optionally stop `hermes-gateway.service` if inside an Owner-approved window).

### 2. Staged rollback execution

Run this single command from the operator shell. It copies and byte-verifies the `0.8.0` backup before moving `/root/.quant-v080-venv` aside, retains both the original backup and the displaced RC2 venv, and keeps `/root/.quant-v080/*.sqlite` untouched outside the swap:

```bash
sudo bash -euo pipefail -c '
  venv=/root/.quant-v080-venv
  backup=/root/.quant-v080-venv.backup-0.8.0-20261125
  [[ -d "$venv" && ! -L "$venv" && -d "$backup" && ! -L "$backup" ]]
  [[ $(stat -c "%a:%u" "$backup") == 700:0 && -x "$backup/bin/python" ]]
  rollback=$(mktemp -d /root/.quant-stage4a-rollback.XXXXXXXX)
  cp -aT -- "$backup" "$rollback/restored"
  diff -qr --no-dereference -- "$backup" "$rollback/restored"
  chmod 0755 "$rollback/restored"
  mv -T -- "$venv" "$rollback/rc2"
  if ! mv -T -- "$rollback/restored" "$venv"; then
    mv -T -- "$rollback/rc2" "$venv"
    exit 1
  fi
  printf "Restored %s\nRC2 retained at %s/rc2\n" "$venv" "$rollback"
'
```

### 3. Mid-swap interruption recovery

If power loss, `SIGKILL`, or shell disconnection interrupts the command, inspect `ls -ld /root/.quant-v080-venv /root/.quant-stage4a-rollback.*` and recover according to the exact observed state:

| Observed state | Cause | Exact recovery command |
| --- | --- | --- |
| `/root/.quant-v080-venv` still exists and `$rollback/rc2` does not exist | Interrupted during `cp -aT` / `diff -qr` before first `mv` | Remove partial staging dir (`sudo rm -rf "$rollback"`); RC2 venv is intact. Re-run staged rollback from step 2 if rollback is still desired. |
| `/root/.quant-v080-venv` does **not** exist; `$rollback/rc2` and `$rollback/restored` both exist | Interrupted between the first `mv` and second `mv` | To **complete rollback to `0.8.0`**: verify `sudo diff -qr --no-dereference /root/.quant-v080-venv.backup-0.8.0-20261125 "$rollback/restored"` and run `sudo mv -T -- "$rollback/restored" /root/.quant-v080-venv`. To **restore RC2 instead**: run `sudo mv -T -- "$rollback/rc2" /root/.quant-v080-venv`. |
| Both `mv` calls failed (or `$rollback/restored` incomplete) and `/root/.quant-v080-venv` is missing | Filesystem error during swap | Inspect `dmesg` / disk space (`df -h /root`); if `$rollback/rc2` is intact, restore `sudo mv -T -- "$rollback/rc2" /root/.quant-v080-venv`, otherwise copy cleanly from `/root/.quant-v080-venv.backup-0.8.0-20261125`. |

### 4. Post-swap verification

Verify the restored venv before resuming any QUANT activity:

```bash
/root/.quant-v080-venv/bin/python -B -m pip check
/root/.quant-v080-venv/bin/quant doctor
/root/.quant-v080-venv/bin/python -B -c "import importlib.metadata as m; print({p: m.version(p) for p in ('quant-transport','quant-core','quant-agent-bridge')})"
```

A running `hermes-gateway.service` process retains previously imported modules in memory across the venv swap. Schedule an Owner-approved `systemctl restart hermes-gateway.service` window after completing rollback, then check the restored distribution versions with the command above. The RC2 checker will report `NON_RC2_ON_DISK` against a restored 0.8.0 venv.

## Stage 5 unified RC2 candidate recurrence

The V2 opt-ins are `quant scan --radar-v2` and
`quant-bridge send --radar-v2 --card-id <exact card ID>`. The
legacy CLI and 4h/1h approval remain available with their existing semantics.
The scheduler uses the fixed V2 templates in this directory. Render them by
dropping the `.in` suffix. They have no install target. The V2 service uses a
separate `owner-recurrence-v2.json` and loaded-timer verification. It requires
a pre-provisioned mode-0700 `/root/.quant-v080-radar-v2`, where the cache, immutable
sidecars, tick ledger and analysis queue live. The operator journals remain in
`/root/.quant-v080`. The scan itself writes its normal public evidence and B2
journal there. The scheduler retains the existing inaccessible Hermes and
workspace paths.

The clock grid is UTC at minute 00, 05, …, 55. Systemd starts at second 15.
The accepted dispatch window is seconds 15 through 45. The collector applies the
existing 2-second venue close grace and the scanner requires the completed 5m
boundary to match the tick before evaluating B2. At minute 00, 15, 30 and 45
one full plan evaluates the three symbols. Intermediate ticks require a fresh
canonical WATCH/CANDIDATE, WATCH/TRIGGERED or EXECUTABLE episode within its original
deadlines. They evaluate only the eligible symbols using the newly admitted
full-plan publication. The normal tick also serves eligible active episodes.
B2 retains 1H setup, independent closed 15m confirmation, 5m/quote actionability
and the 90m trigger and 120m expiry policy. At 00:00, 04:00, 08:00, 12:00, 16:00
and 20:00 UTC the analysis queue coalesces a summary with that tick's events.
When a scan produces no usable data the receipt gives an explicit suppression.

The nonblocking scheduler lock spans scan, sends and queue insertion. The tick
ledger records skips and commits a full reservation before invoking the scanner.
A restart, partial scan, killed service or uncertain result leaves the reservation
spent. Failed or missed ticks have no catch-up. Corrections to the host clock
cannot replay an earlier tick. Each request still passes the transport's own
rate, family, headroom, cooldown and sticky-stop guards. Delivery revalidates
approval for each card. Review the outbox and the partial result before any
operator action when a delivery is uncertain.

| Plan A route | GETs | Debit |
|---|---:|---:|
| venue time and exchange info | 3 | 3 |
| completed klines | 15 | 15 |
| ticker, open interest and mark | 9 | 9 |
| book ticker and depth | 6 | 12 |
| OI history | 3 | 0 |
| funding history | 3 | 3 × approved funding debit |
| total at debit 5 | 39 | 54 |

At 96 normal cycles the request ceiling is 3,744 GET/day, with modeled weight
5,184/day at funding debit 5. At 288 cycles it is 11,232 GET/day and modeled
weight 15,552/day at debit 5. The theoretical full-policy weight ceiling is
69,120/day at 240/cycle. These are planning bounds. The separate Owner record
must set cycles, requests and weight at or below its explicitly approved
ceilings and must cover any desired active cycles. A normal scan is one cycle
even when it coincides with active repricing. Without unrelated use, consecutive
five-minute ticks leave time for the existing 60-second limits to clear within
the 120-second collector deadline. Three OI and three funding calls per cycle
can overlap at most one neighboring cycle within a rolling five-minute window.
Live venue/header/shared-IP limits and host behavior must be measured in Field.

The Wave I collector requested all 15 kline windows. Its cold bootstrap
selects up to eight prior verified, same-lane publications in admission order.
Uncovered windows and uncertified OI remain explicitly unavailable or partial.
The first published card sidecar is immutable. See Wave II-A below for
incremental collection and the retained full-plan reservation.

### Staged authorization records

Obtain independent QA before asking for each separately signed scope. The
following text is a template. Fill every placeholder with exact values.

- **Staged upgrade and runtime proof** — “I authorize staging commit
  `<commit>` and release manifest SHA256 `<manifest>` with the four wheel
  SHA256s listed in that manifest, under `<staging location>`. I authorize
  switching those verified assets, one controlled `hermes-gateway.service`
  restart between `<start UTC>` and `<end UTC>`, and one private startup
  challenge bound to that manifest. Roll back to `<previous exact pins>`
  on failed identity, startup or tool checks. Preserve operator files and
  existing symlink targets unless separately approved.”
- **Bounded Field** — “I authorize `<N>` retry-free full Plan A scans,
  no more than `<GET>` GET and `<weight>` total, between
  `<start UTC>` and `<end UTC>`, for `<release/policy pins>`.
  I authorize deterministic V2 sends only to `<recipient ID/type/endpoint
  bound by Feishu config SHA256>`. Model Field requires a separately verified
  adapter and authorization for `<provider/model, limits, destination>`.
  Layer C is outside this Field unless it is expressly included in a
  subsequent authorization.”
- **Recurrence** — “I authorize only the verified `<manifest SHA256>` and
  `S5_UTC15_NORMAL_UTC5_ACTIVE_UTC4H_SUMMARY_FULL_PLAN_V1`, at 15m normal,
  5m active and 4h summary, from `<start UTC>` to `<expiry UTC>`. Reserve
  at most `<cycles>` cycles, `<GET>` requests and `<weight>` weight per
  UTC day. Bind the market config SHA256, Feishu config SHA256 and destination
  to `<exact values>`. Leave Layer 2 locked and TRADE disabled. Revoke on
  unexpected usage, drift, or venue restrictions.” Put those fields in
  `owner-recurrence-v2.json`, using the shipped revoked example as a shape.

## R2 closeout alert selection and manual V2 Field

Each scan still records every evaluated B2 card. Recurrence and manual Field
share the same deterministic classification. A first WATCH or EXECUTABLE
within the existing strategy episode can notify. Material invalidations are
structural invalidation, missed no-chase and opposing 4H regime. Material
blocker changes use the immutable decision reasons. Waiting for an independent
15m trigger, wick or body confirmation, and ordinary entry-zone quote
movement do not produce blocker alerts. Compare entry bounds numerically and
use the immutable B2 4H direction. A transition that recurs after an
intervening semantic state has its own occurrence ID.

Recurrence recognizes one 4H summary event per UTC slot. The exact-card
sender can deliver up to one card per symbol and three per slot. A coincident
summary and material event for the same symbol use one message. The scheduler
receipt identifies the summary and any overlapping event. AI queues one
coalesced batch and remains independent of deterministic delivery. A regular
no-setup day produces only the six scheduled summaries, subject to freshness,
approval and safety checks.

A private ledger reserves the destination and semantic event before dispatch
and records the exact immutable card digest. A subsequent invocation can
reconcile a matching acknowledgement or failure from the append-only Outbox.
A reservation with no conclusive receipt stays unknown and gets no automatic
resend. After the first failed or unknown effect, later selected symbols for
that invocation remain unattempted. Review both ledgers before any manual
decision.

For a separately approved one-shot Field later, stage the exact release and
run the following from the staged installation during the approved quarter
hour at seconds 15 through 45:

```sh
/root/.quant-v080-venv/bin/python -I -B /etc/quant-s6-radar/run_radar.py --manual-v2-field
```

The root-owned mode-0600 `/etc/quant-s6-radar/owner-v2-field.json` requires
schema `QUANT_S5_V2_FIELD_ONE_SHOT_V1`, a new 64-hex `approval_id`, exact
quarter-hour `tick_utc`, UTC validity of at most ten minutes, the release
manifest, market configuration and Feishu configuration SHA256s, the exact
destination, `max_gets: 39`, `max_weight` at or below 240, `retry: 0`,
`revoked: false`, and a `unit_states` entry for each radar and analysis
service and timer. Each must be observed inactive and either explicitly
`ABSENT` or loaded and `DISABLED`. Missing or ambiguous systemd state
blocks the run. The single reservation is charged to the same tick ledger
as recurrence and survives restart. An expired approval, a missed tick,
an enabled timer, and exhausted budget each block the scan.

Set `demonstrate_no_setup: true` only to allow an exact-card delivery for a
fresh genuine NO_SETUP during that one Field. The dispatch receipt labels
such sends `FIELD_DEMONSTRATION` under `BOUNDED_FIELD_EVIDENCE`. The cards
retain their original NO_SETUP status and standard layout. With
`demonstrate_no_setup: false`, Field does not send a routine NO_SETUP,
including at a 4H boundary. Set `enqueue_analysis: true` only if the One-shot
Field grant explicitly permits writing the analysis queue. It grants no
provider call. The receipt reports scan, reserved and observed attempts,
cache/context, card IDs, render and delivery, and analysis separately.

The Wave I Field closeout used a full-plan reservation and retry zero.
No live Field or recurrence was enabled during closeout.

## Wave D1 native Runs and Card B

Card A cadence and exact-card Feishu delivery are unchanged. One immutable
advisory Card B may reference multiple exact Card A payloads. Its delivery
uses the same TLS and claim/ack logic in a separate private analysis outbox.
A failed or uncertain B effect cannot change A's outbox state or its budget
preflight. The persisted artifact precedes delivery. The second authorization
check covers the release, served route, artifact freshness, destination and
Feishu credential pin. Stale artifacts are available only for historical
review, with no automatic retry after an unknown delivery effect.

The native Runs fixture uses the fixed loopback listener 127.0.0.1:8642, static
instructions, and the declared session key `quant:proactive:v1`. The dynamic
facts travel in a JSON user tail with no credential or transcript. The v2
ledger records request fingerprint and idempotency intent before the POST.
A lost admission response keeps the single slot occupied without reposting.
An exact recorded run ID can be polled following a restart. A 90-second
deadline or an approval wait can issue one stop. An accepted stop leaves the
slot occupied until an exact terminal observation. The program has no route
to approve, steer, or resolve an unknown admission.

The existing 30 ordinary and 60 hard *physical* per-UTC-day upstream policy
requires a proven fail-closed boundary across all retry, fallback, auxiliary
and background paths. The separate subordinate fixture ledger reserves
10 ordinary and 20 total runs per UTC day and protects six summary slots.
Its counts do not implement the physical cap. The checked-in service remains
inactive, network-denied and incapable of production dispatch. The listener,
effective runtime, tool authority, native memory isolation and hard physical
budget require separate evidence and authorization.

Read-only human follow-up uses `quant_query(kind=analysis)` with a full exact
card ID, at most ten records and optional `before_ms`. A missing ledger
returns an empty history without initialization. No model call or session
mirror is required. The additive v2 migration retains legacy queue entries,
budgets and receipts. A code rollback keeps the database and its v2 tables.
Preserve unresolved reservations and artifacts on any subsequent re-upgrade.

## Package I-1 monitoring configuration

The default USD-M perpetual universe is BTCUSDT, ETHUSDT, and SOLUSDT. To
change it, add a `symbols` array to the owner-pinned personal configuration.
Supply 1–10 unique uppercase USDT symbols in scan order. Eligibility still
comes from the scan's exchange information. Package I-1 updated
`market_context/context.py`, `market_context/contracts.py`, and
`market_context/orderflow_proxy.py` for multi-symbol compatibility. The
`market_context/` package remains standard-library-only and received zero
changes in I-2 and I-3. A 10-symbol scan with a funding
debit of 5 reserves 123 requests and 173 weight, so set `budget.max_requests`
and `budget.rolling_60s.requests` to at least 123. The existing 240 per-cycle
weight ceiling and the 60-second venue and shared-IP headroom guards apply.
Scheduled recurrence also reserves each full plan against the owner-approved
UTC-day limits for cycles, requests, and weight. The transport ledger caps
rolling 24-hour usage at 35,424 requests and 69,120 weight, including debits
from archived ledgers.

The timer template defaults to a normal scan every 15 minutes and active
episode checks every 5 minutes. It wakes 15 seconds after each five-minute
boundary. For fixed 15- or 30-minute schedules, render the service argument,
timer calendar, and owner recurrence record as a matched set.

| Cadence | Service argument value | Timer `OnCalendar` | Approval `normal_minutes` / `active_minutes` |
| --- | --- | --- | --- |
| Default | `15m-5m` | `*-*-* *:00/5:15 UTC` | 15 / 5 |
| Fixed 15 minutes | `15m-15m` | `*-*-* *:00/15:15 UTC` | 15 / 15 |
| Fixed 30 minutes | `30m-30m` | `*-*-* *:00/30:15 UTC` | 30 / 30 |

The fixed schedules use approval policy `S6_UTC_GRID_CONFIGURED_FULL_PLAN_V1`.
The scheduled runner holds the private Radar scan lock across collection and
publication. An overlapping invocation exits with status 75.

Set `"event_bus": {"enabled": true}` in the owner-pinned personal configuration
to publish grounded candidates into `candidate_events.sqlite` in the private
Radar sibling directory. Omit the object or set `enabled` to false to leave the
bus off. Optional settings are `cooldown_seconds` (1800), `ttl_seconds` (900),
`max_pending` (256), `max_rows` (8192), and `retention_seconds` (604800).
Retention must cover both TTL and cooldown. The queue reports capacity
rejections, retains terminal rows for deduplication through the retention
window, and reuses their storage after expiry. Each successful recurrence
prunes finalized card-context sidecars to seven days, 2,048 files, and 64 MiB.

The I-2 and I-3 contracts are in `quant_core.monitoring_contracts`, including
the Draft 2020-12 JSON Schemas and the semantic validators. Candidates carry
public market provenance and a digest-bound Radar summary. The default
read-only account provider returns `UNAVAILABLE_LOCKED`. Newly configured
symbols enter the local monitoring bus. The approved S9 strategy selection
and the legacy Feishu/analysis surfaces retain their own symbol eligibility.

## Package I-2 event advisory dry run

The event advisory consumer defaults to off. To enable its offline fixture
for an approved recurrence, add `"event_advisory": {"enabled": true}` to the
owner-pinned personal configuration and enable the I-1 `event_bus`. The
recurrence reports local Card A and optional Card B payloads in
`event_advisory_dry_run`. The fixture uses `model_requested: "fixture-v1"`.
The existing Core card delivery path and authenticated human feedback handler
continue to use the original Card A contract. Card B has no action controls.

Event bus readbacks and dry-run receipts expose two outcome fields.
`advisory_status` is `VERIFIED`, `REJECTED_FALLBACK`, or `NOT_GENERATED`.
A verified dry run records `READY_FOR_DELIVERY` and
`reason: DRY_RUN_VERIFIED`. A rejected or expired event reports `NOT_SENT`.
Feishu send outcomes remain in the runner's external `delivery` records.

| `event_advisory` setting | Default | Accepted range or value |
| --- | ---: | --- |
| `enabled` | `false` | JSON boolean |
| `symbol_cooldown_seconds` | 900 | 0–86,400 |
| `daily_call_cap` | 12 | 1–48 per UTC day |
| `max_event_age_seconds` | 300 | 30–900 from event tick, within the bus TTL |
| `max_input_tokens` | 4096 | 128–8192 |
| `max_output_tokens` | 512 | 128–2048 |
| `timeout_ms` | 5000 | 1–10,000 |
| `max_events_per_cycle` | 3 | 1–5 |
| `model_requested` | `fixture-v1` | `fixture-v1` for the runner |

The gate checks the exact Card A and Radar V2 sources before reserving quota.
It admits Core WATCH and EXECUTABLE candidates and classified structural
shifts. A structural shift can describe a Core NO_SETUP state. An interrupted
lease can be reclaimed until the invocation is charged. After that charge,
expiry records an uncertain invocation and prevents automatic replay. The
bus stores the terminal result before returning any dry-run card payload.
Timeouts and invalid backend replies produce a rejected receipt and Card A
alone. The verifier accepts only the supplied codes and renders text from
those codes. Numerical values and statuses come from Core.

The runner uses `AccountContextV1` with the default `UNAVAILABLE_LOCKED`
provider. The prompt includes the locked status and requires the backend to
avoid inferring balances or positions. The gate can accept validated FRESH
or STALE fixtures. Only FRESH contributes aggregate metrics to its prompt.
The backend must honor the token and time limits it receives. The gate also
caps UTF-8 bytes conservatively for byte-backed tokenizers, and discards
late results.

## Package I-3 offline Layer 2 account context

Layer 2 defaults to `LAYER2_LOCKED`. Setting `layer2.enabled` to true requires
a separate owner-only approval artifact and pins its exact SHA-256 through
`layer2.approval_path` and `layer2.approval_sha256`. The artifact is
`layer2-offline-approval.json` with schema `QUANT_LAYER2_READONLY_APPROVAL_V1`. I-3 accepts only `OFFLINE_LOOPBACK` mode
within the artifact's UTC validity window. The artifact binds the loopback
port, direct or explicit local proxy profile, CA digest, symbol universe, and
cache TTL. Missing, revoked, malformed, expired, or live-mode approvals leave
Layer 2 `LAYER2_NOT_AUTHORIZED` and the account provider
`UNAVAILABLE_LOCKED`. The existing market-only recurrence can still run.

| Layer 2 GET path | Snapshot input |
| --- | --- |
| `/fapi/v2/account` | USDT margin and equity aggregates |
| `/fapi/v2/balance` | Independent USDT available-balance check |
| `/fapi/v2/positionRisk` | Signed notionals and position-side validation |

The loopback fixture transport uses unsigned time witnesses to bracket the
signed reads. It uses an exact HMAC-SHA256 query, a receive window of at most
5,000 ms, pinned CA bytes, and hostname verification. Direct sockets and
proxy CONNECT targets are both loopback. The Binance hostname identifies
the fixture TLS peer. The transport performs zero retries. It durably records
403, 418, and 451 stops and a bounded 429 cooldown.

The approval directory must be canonical, outside Git, and owned by the
process UID with mode 0700. The approval and adjacent
`synthetic-credentials.json` must be single-link regular files with mode
0600. The adjacent `synthetic-ca.pem` must match the pinned digest. The
transport accepts only synthetic credential values. It keeps signed wire
data and raw responses in memory. The normalizer selects only typed USDT
amounts and configured-symbol exposures. Account identifiers, emails,
secrets, signatures, and action fields are excluded from published data,
errors, and persistence.

The 0600 `account_context.sqlite` cache contains one verified aggregate
snapshot bound to its approval. The reader returns `FRESH` within the
approved 1–300 second TTL and `STALE` afterward while the approval is active.
A missing, corrupt, or insecure cache, clock fault, or transport stop
returns `UNAVAILABLE_LOCKED`. The scheduled advisory runner only reads the
cache. It never loads credentials or refreshes the account transport. I-2
receives `AccountContextV1` and keeps Card A and Core decision values intact.

## Wave II-A collection and local records

Radar V2 plans the 32 finalized bars per symbol and timeframe after the
opening venue clock witness. A fresh contiguous watermark lets it fetch only
the new suffix. An unchanged timeframe needs zero kline GETs. A small hole
uses the exact missing contiguous spans, up to four missing bars per frame.
Cold, stale, anomalous, corrupt, or unverifiable cache windows use a full
frame fetch. The plan falls back to the full scan if the sum of kline
requests would exceed the full-plan envelope. Publications bind every reused
candle to its earlier durable raw receipt so replay can rebuild the market
with the cache absent. A reused candle reflects the latest version verified
from the cache and its receipt. Corrections the venue has yet to expose to
a subsequent fetch cannot be observed.

The recurrence and Field ledgers still reserve the full-plan maximum.
The transport debits actual GETs and weight with retry zero. The single
configured local proxy opens its circuit after two consecutive scans with
wire failures. A scan arriving during the 60-second cooldown spends zero
GETs. The next scan can probe in half-open state. A wire failure opens the
circuit again, and a healthy scan closes it. Venue stop and rate-limit
guards retain precedence. Direct transport has no proxy circuit.

`prospective_scorecard.sqlite` lives in the Radar V2 state directory with
mode 0600. `prospective_signals_and_outcomes` captures each bound deterministic
WATCH or EXECUTABLE evaluation with an active directional episode before
event or delivery filtering. WATCH levels remain null when the B2 preview
has no established entry or target. The signal fields are immutable, and
an outcome can complete once. Expiry processing uses only fully opened and
closed subsequent five-minute bars. Excursions are observed MFE and MAE.
Intersecting stop and target within one bar or an incomplete path is
ambiguous. A hypothetical net-of-cost return requires separate causal
evidence and explicit completion. The actual-trade reconciliation table
`actual_trades_reconciliation` accepts separately sourced human-logged or
Layer 2-reconciled events. Its optional sample link preserves that distinction.

`runtime_telemetry.sqlite` keeps the most recent 512 local cycle records
with mode 0600. Each row records the tick, duration, request and weight
debits, cache mode, breaker state, event queue depth and oldest age, advisory
invocation count, delivery status counts, and host MemAvailable. Unverified
metrics can be null. Delivery counts omit card IDs, destinations and payloads.

## Wave II-A Layer 2 foreground read-only refresh

Layer 2 remains `UNAVAILABLE_LOCKED` by default. A live refresh requires
an active owner-supplied `layer2-readonly-approval.json` and access to its
pinned, independently read-only credential file. The offline loopback
artifact and scheduled advisory cache policy keep their existing behavior.

The live approval has exactly these JSON fields. Timestamp values are UTC
epoch milliseconds, the window is start-inclusive and end-exclusive, and
its maximum length is 24 hours. Set `profile` to the illustrated direct
profile or use `{"mode":"EXPLICIT_LOCAL_PROXY","proxy_uri":"http://127.0.0.1:3128"}`.
Both SHA-256 values are lowercase hex digests of exact file bytes.

```json
{
  "schema": "QUANT_LAYER2_LIVE_READONLY_APPROVAL_V1",
  "mode": "LIVE_READONLY",
  "revoked": false,
  "not_before_ms": 1796126400000,
  "expires_ms": 1796130000000,
  "host": "fapi.binance.com",
  "port": 443,
  "allowed_get_routes": ["/fapi/v2/account", "/fapi/v2/balance", "/fapi/v2/positionRisk"],
  "profile": {"mode": "DIRECT", "proxy_uri": null},
  "ca_path": "/absolute/path/to/ca-bundle.pem",
  "ca_sha256": "<64 lowercase hex characters>",
  "credential_path": "/absolute/private/path/credentials.json",
  "credential_sha256": "<64 lowercase hex characters>",
  "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
  "cache_ttl_seconds": 60
}
```

Keep both approval and credential files as single-link regular files with
mode 0600 in owner-only mode 0700 directories outside Git. The credential
JSON contains exactly `api_key` and `api_secret`, both strings. Use an
approved CA bundle and a key whose permissions have been verified as
read-only. Run the command in a foreground terminal. The state directory
is the private cache root and receives `account_context.sqlite`.

```sh
quant account-refresh --live-readonly \
  --approval /absolute/private/path/layer2-readonly-approval.json \
  --state /absolute/private/path/radar-state
```

The command reports only the refresh status. It brackets the three signed
GETs with unsigned venue time witnesses, checks the 5,000 ms receive
window, verifies the pinned CA and Binance hostname, and honors the
durable venue stop and cooldown. The cache supplies `AccountContextV1`
and the new single-asset `AccountRiskSnapshotV1` and `PositionSnapshotV1`
contracts through an explicitly bound `ReadOnlyAccountContextProvider`.
Its cache reads require the approval only. They use the TTL to distinguish
`FRESH` from `STALE` while the approval is valid. Position records contain
only observed open positions and leave unavailable liquidation references
null. The three routes provide no fill, realized PnL, or protection-order
reconciliation evidence. Rotate the approval with the credential digest
when the key changes. Proactive AI and S9 require their existing separate
activation.

## Wave II-B1 opportunity triage, Fixed-R sizing, EventAdvisoryV2, and Position Guardian

### Opportunity Triage (`quant_core.opportunity_triage`)

Opportunity Triage separates deterministic **hard admission** (source provenance,
freshness, `WATCH`/`EXECUTABLE` eligibility, valid invalidation level and defensible
`TP1` target, quote spread/liquidity completeness, and minimum net-of-cost R:R) from
**soft ranking** (cost-adjusted R:R, relative strength, 1D/4H regime match, and
correlated directional exposure penalty across all nonzero portfolio positions).
Each assessment freezes into `OpportunityAssessmentV1` with a digest-bound
`assessment_id`, linked `sample_id`, `admitted` boolean, `admission_reasons`,
`soft_score`, `rank` (`1..N` only when admitted, `null` when rejected), `rr_net_of_cost`,
and `evidence_refs`. When supplied a `ProspectiveScorecard`, triage captures all
eligible prospective `WATCH`/`EXECUTABLE` candidates into
`prospective_signals_and_outcomes` **before** filtering, preserving rejected and
deferred candidates without polluting `actual_trades_reconciliation`. Ranking never
promotes `NO_SETUP` or `WATCH` to `EXECUTABLE`.

### Portfolio-Aware Fixed-R Risk & Sizing (`quant_core.portfolio_risk`)

`OwnerRiskPolicy` enforces Owner V2.1 defaults and hard ceilings:

| Setting | Default | Accepted range / ceiling |
| --- | ---: | --- |
| `per_trade_risk_pct` | `0.02` (2%) | `[0.02, 0.04]` (2%–4%, hard ceiling 4%) |
| `max_portfolio_risk_pct` | `0.06` (6%) | `[0.06, 0.10]` (6%–10%, hard ceiling 10%) |
| `correlated_cluster_risk_pct` | `0.04` (4%) | `(0, max_portfolio_risk_pct]` |
| `fee_bps` / `slippage_bps` | `5` / `5` | `0–100` / `0–200` bps per side |
| `max_leverage_cap` | `5` | `(0, 20]` |

Fixed-R sizing uses a fresh account snapshot and its complete position sequence.
The position count and signed/gross notional totals must reconcile exactly, and
each `(symbol, position_side)` must be unique. Pass an explicit `now_ms` and a typed
open-order snapshot. The account maximum age is 300 seconds and the order
maximum age is 120 seconds. A future capture, a locked snapshot, duplicate
orders, or either source falling outside fresh `OK` makes sizing unavailable.

Every nonzero position, including off-universe legs, must have fully covered
exchange protection. An unprotected, partially protected, unknown, or breached
stop causes `SIZING_UNAVAILABLE` with a reason code. Manual plans can inform
Guardian alerts. They do not contribute exchange coverage or residual risk.
Sizing budgets against the farthest adverse observed protective stop for each
position and uses the minimum of the per-trade, residual portfolio, and residual
cluster budgets. Quantity floors to the instrument step after applying margin,
portfolio leverage, risk, and instrument constraints. The caller supplies the
instrument's step, tick, minimum quantity/notional, account-configured
instrument leverage, and maintenance-margin rate. Local liquidation buffers
are deterministic estimates. Venue margin tiers, position mode, order execution,
gaps, and slippage can make realized outcomes different.

### Grounded V2 advisory and delivery

- `EventAdvisoryGate.run_one_v2` requires a verified and admitted Core assessment
  bound to the event's symbol, tick, source card, and episode for proactive
  `WATCH` or `EXECUTABLE` opportunities. The gate uses `ZERO` for routine or
  invalid events, `FAST` for standard admitted opportunities, and `STRONG` for
  high-priority or conflicting evidence.
- Card A gets its actionable levels and `market_status` from Core structured
  fields. Card B carries critique. Any model numeric reference must bind
  to a named Core field and its exact signed decimal value. Position keys
  include symbol and position side, and order keys include category and order
  ID. Numeric claims, including percentage expressions, stay out of model
  prose. Lexical checks screen known promotion patterns and private-data
  patterns. They are not a formal verification of unrestricted multilingual
  prose. The structured Core fields are the sole authority.
- The model payload is a typed projection of market, account, position,
  exchange-order, sizing, and assessment facts. Arbitrary card and sidecar
  fields are excluded. Free-text notes are redacted for credentials, auth or
  HMAC tokens, unexpected digests and long tokens, numeric UIDs, and email
  addresses. Invalid model text is discarded, and backend exceptions are
  recorded by bounded reason code.
- A fresh, authorized opportunity can return Card A with
  `LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK` when provider authority, budget,
  context, availability, or verification prevents Card B. Delivery
  authorization is checked separately at the final boundary on all paths.
  Locally composed opportunity cards report `READY_FOR_DELIVERY`.
- Critical Guardian alerts bypass the provider. Delivery still requires
  an enabled policy, an affirmative check, freshness, and a unique durable
  alert reservation. Composition reports `READY_NO_LLM`. A supplied sender
  must acknowledge to report `SENT`. A blocked or unconfirmed send reports
  `NOT_SENT`, and duplicate alert IDs are suppressed across restarts.

### REST Position Guardian & GET-Only Normal + Algo Open Orders

Layer 2 (`quant_transport.layer2`) extends its strictly `GET`-only route allowlist
(zero `POST`/`PUT`/`DELETE`, zero Layer 3 trade routes) with:

| Layer 2 GET path | Category | Notes |
| --- | --- | --- |
| `/fapi/v1/openOrders` | `NORMAL` | Ordinary open orders; reuses HMAC-SHA256 signer, `0600` ACLs, 4 MiB cap, `retry=0`, 5,000 ms clock guard, durable stop/cooldown |
| `/fapi/v1/openAlgoOrders` | `ALGO` | Conditional/Algo open orders; verify official Binance endpoint and read-only API key permissions before live activation |

Both routes normalize into `OpenOrdersSnapshotV1`. Each record binds
`(symbol, position_side)` and carries original, executed, and remaining
quantity alongside independent `reduce_only` and `close_position` flags.
Both sources must be fresh `OK` before Guardian determines protection. A
missing, stale, unqueried, or unsupported source means `PROTECTION_UNKNOWN`
even with observed stops. Those observations remain in the report. With
complete visibility, an active stop bound to the exact leg must close the
position or supply enough remaining quantity in aggregate for
`EXCHANGE_PROTECTED`. A shortfall yields `PARTIAL_PROTECTION`. Zero valid
matched stops yields `UNPROTECTED`.

Guardian reuses the signed GET order capture independently of any five-timeframe
scan. It checks all nonzero positions and keeps manual plans separate from
exchange observations. Before any live venue verification, confirm route and
field semantics, venue/position mode, margin tiers, and independently proven
read-only key permissions under a fresh Owner approval. The integrated runner
accepts only an offline Layer 2 policy with a loopback fixture port.

### Run the opt-in Wave II offline cycle

Radar's existing timer and manual field CLI retain their existing entry points.
The offline runner is opt-in through the Python entry point
`run_field(wave2_offline={...})` in `infrastructure/s6-radar/run_radar.py`.
An empty mapping or `enabled=False` returns `WAVE_II_DEFAULT_OFF` before I/O.
For an offline run, pass `enabled=True`, a private fixture state root,
`TriageCandidate` objects with synthetic Core cards and bound Radar contexts,
the cycle tick, a fixture clock, and an approved loopback `Layer2Policy`.
Supply the per-symbol `(InstrumentConstraints, leverage, maintenance_margin_rate)`
tuple and an explicitly enabled V2 advisory policy. Provider and delivery
authorization are independent inputs that default to false.

The runner captures prospective samples before filtering, sizes admitted
opportunities from one account-cache read and a lightweight open-order capture,
runs V2, then evaluates Guardian and prepares critical cards. Use the built-in
fixture backend or bind `NativeHermesAdvisoryBackend` to a single-turn callable
owned by the Hermes host. The fixture gate injects a local callable and exercises
both verification and timeout fallback. Native host provisioning and live
provider approval are outside this offline path. `retain_watchlist=True` writes
bound B2 review details locally for later Feishu interaction. Human watchlist
transitions and external sends require their own authorized actions.

Run the offline example and its six finding regressions with:

```bash
python3.12 -B -m pytest -o 'addopts=-ra -p no:cacheprovider' -q tests/phase02/test_w2_fix_b1_integration.py
```

## Wave II-B2 daily review

### Durable watchlist and Feishu (R03)

The `quant-s5-daily-use` Hermes companion ships alongside the pinned `quant-s5`
asset. For an approved release, install the companion next to the pinned
plugin, install the `quant-daily-use` skill, and select the companion in the
Hermes enabled plugin list in place of `quant-s5`. The companion loads and
verifies the sibling's source and registers the existing tools and gateway
hooks once. This package was tested offline without changing the active Hermes
configuration.

The paired human uses the existing native Hermes `quant_query` tool with
`kind="daily_use"`. The gateway derives the actor and request IDs from the
captured Feishu delivery and the local pairing policy. A session key or a model
argument cannot establish the actor. Responses carry a pseudonymous
`actor_principal`, a `request_id`, and `source_refs`.

- `details` accepts one complete `episode_id` or a `symbol`. It returns
  deterministic Card A plus retained `OpportunityAssessmentV1` and
  `EventAdvisoryV2` evidence when available. An advisory grounded in private
  inputs is represented by its public provenance and verification status.
- `track`, `skip`, and `intended_action` take a complete `episode_id` and an
  optional note. The paired human sends `QUANT` followed by the exact JSON
  action, for example `QUANT {"action":"track","episode_id":"<full episode ID>"}`.
  Hermes passes that object as the tool's `review` argument. A replay or
  repeated state leaves one transition in history. The local
  `opportunity_watchlist.sqlite` is independent of Event Bus expiry and purge.
  `INTENDED_ACTION` records a human intention. Exchange fill and realized PnL
  remain unverified.
- `manual_journal` takes an explicit `QUANT` JSON command with
  `journal_entry_id`, `event_kind` (`TRADE_OPEN` for an initial human report
  or `TRADE_NOTE` to append a note), `direction` (`LONG` or `SHORT`), and
  an `episode_id` or `symbol`. Notes and reported financial values stay in
  the local manual journal. The response returns provenance and unverified
  fill status.
- `query` uses the captured natural-language question. For example, “Show
  BTC market, account and watchlist” reads native market context, the account
  status recorded on the card, and watchlist entries. Journal queries surface
  provenance and event metadata. Explicit memory searches can include quoted
  keywords or `tag:process`. Secrets, raw principal identifiers, UIDs, and
  email addresses are filtered before disclosure.

Place `opportunity_watchlist.sqlite` and `trade_memory.sqlite` in the local
Radar state directory alongside `candidate_events.sqlite`. Use an owner-only
`0700` state directory and `0600` database files. Keep these stores and their
backups local.

### Exchange history and reconciliation (R04)

Layer 2 is locked by default. A separate, current Owner approval must enumerate
each history route and symbol explicitly. The foreground command
`quant account-history-sync --live-readonly --approval <approval> --state <layer2-state>
--route <trades|income|orders> --symbol <symbol> --start-ms <utc-ms> --through-ms <utc-ms>`
uses the same account cache stop guard as `account-refresh` when given the same
state directory. Use a dedicated history database for each approved exchange
account. The three routes are signed GETs:

- `/fapi/v1/userTrades` reads exchange fills.
- `/fapi/v1/income` reads income, including realized PnL, commissions and funding.
- `/fapi/v1/allOrders` reads historical ordinary orders.

The cursor advances through bounded, inclusive time windows. Full windows are
split and dense, single-timestamp income uses its page cursor. Each invocation
defaults to four pages, with a hard cap of 16. Reuse the original `--start-ms`
and extend `--through-ms` to continue forward. A dense single-timestamp trade or
order result reports a partial sync if its page is full. A larger `--limit`
(up to 1,000) can resolve that saturation. To refresh statuses of previously
seen orders, use `--refresh-orders` with a fixed time window and repeat that
window until its separate cursor completes. Server retention can limit older
coverage. A per-page response cap, clock guard, zero retries, and the durable
403/418/451 stop and 429 cooldown apply.

Local `reconcile_review` takes an episode and symbol plus explicit exchange
trade/order/income IDs and a prospective sample or journal entry ID as needed.
It opens `exchange_history.sqlite`, `manual_trade_journal.sqlite`, and
`prospective_scorecard.sqlite` separately in read-only mode. An intention or
symbol match creates no exchange association. Funding requires an explicitly
linked income transaction. Realized PnL, fees, and funding come from exchange
observations, grouped by asset. Matching fill and income records are counted
once. Human notes and hypothetical MFE/MAE remain separate. Missing evidence
returns `RECONCILIATION_PARTIAL`; locked or unavailable history returns
`EXCHANGE_HISTORY_UNAVAILABLE` for the exchange lane. Exchange observations
stay local.

### Personal trade memory

Use `TradeMemory.record` locally for explicit human-curated or review-derived
lessons and error patterns. The default capacity is 500 entries. At capacity,
the least recently updated entry is evicted with a stable ID tie-breaker.
`TradeMemory.retrieve` defaults to 10 entries, ordered by recency and then
memory ID, and supports keyword, tag, and symbol filters. Retrieval is read-only
and runs on demand. Memory never modifies strategy, configuration, or risk
policy.

## Wave II-C strategy research

The [static factor registry](../packages/quant_core/src/quant_core/factor_registry.py)
declares each evaluator, its timeframe and warmup, and its causal alignment rules.
Factor inputs must be contiguous finalized UTC bars closed by the venue cutoff
and available by the evaluation cycle. A cutoff lag of 15 minutes or more, stale
frame tails, and insufficient history fail closed. The registry accepts only
compiled-in factor IDs.

The [regime router](../packages/quant_core/src/quant_core/regime_router.py)
classifies the daily background and four-hour local regime using finalized
bars. A new label needs two consecutive closes on its own timeframe. Repeated
evaluations between closes do not advance confirmation. The latest confirmed pair
can carry through a single noisy close within a six-bar confirmation window.
Dislocation immediately invalidates earlier confirmations. Opposing daily and
local directions block the route even when the opposing close is provisional.

| 1D background | 4H local | Shadow route |
| --- | --- | --- |
| `TREND_UP` | `TREND_UP` | `TREND_PULLBACK_SHADOW_V1` |
| `TREND_DOWN` | `TREND_DOWN` | `TREND_PULLBACK_SHADOW_V1` |
| Range or either trend | `RANGE` | `SWEEP_RECLAIM_SHADOW_V1` |
| `RANGE` | Either trend | `SWEEP_RECLAIM_SHADOW_V1` |
| Range or either trend | `COMPRESSION` | `SQUEEZE_OI_SHADOW_V1` |
| Opposing trends, unresolved transition, dislocation, or incomplete evidence | | `NO_ELIGIBLE_STRATEGY` |

- `TREND_PULLBACK_SHADOW_V1` requires aligned directional closes, a prior
  finalized 1H pullback into the hourly EMA20 value zone, and a finalized 15m
  directional reclaim through the preceding 15m extreme. The hourly setup
  must close by the trigger's open, and its evidence must be visible by the
  evaluation cycle. The pullback and reclaim extremes anchor the stop.
  The favorable extreme of the six prior
  hours anchors the target reference. The geometry screen uses at least
  1.5:1 reward to risk after a fixed 10 bp allowance per side for fees and
  slippage. Missing, stale, or ambiguous settled funding fails closed, as does
  directionally crowded funding at or above 5 bp per settlement.
- `SWEEP_RECLAIM_SHADOW_V1` uses 1H and 4H liquidity levels confirmed before the
  trigger hour. The finalized 1H wick must sweep and reclaim a level with
  sufficient relative volume. An ambiguous two-sided sweep is rejected.
- `SQUEEZE_OI_SHADOW_V1` looks for a finalized 4H breakout after compression.
  The lagged OI hour requires 13 timely, unit-certified points, price movement
  in the breakout direction, and at least 2% OI growth verified against matched
  5m volume. Missing, stale, or uncertified data yields `NO_SETUP`.

For the opt-in Wave II offline runner, pass `shadow_inputs` as a sequence of
synthetic `StrategyEvaluationInput` snapshots with one per symbol, bound to the
runner's tick and visible on its fixture clock. The result includes
`shadow_routes` keyed by symbol. This field reports route diagnostics only
and has no effect on the B2 cards, sizing, advisory flow, or S9 activation.

S9 production activation is `DEFAULT_OFF`. Offline evaluation uses explicit
pinned S9 `SHADOW_OBSERVATION` slots and identical market input for the frozen
B2 reference. The three research strategies have the `SHADOW_ONLY` ceiling,
`shadow_only=True`, and `production_eligible=False`. S9 binds selection and
market generation at the cycle boundary.
A valid next-generation selection staged during a cycle takes effect at the
next clean boundary. To roll back, stage a newly approved chained selection
with the frozen B2 eligible slot and empty shadow slots. Existing shadow
journals and prospective observations remain available.

Use `ProspectiveScorecard.capture_shadow_cycle(receipt_path, cycle_id=...)` on
a verified completed S9 receipt to record journal-backed shadow observations.
Repeated capture of the same cycle is idempotent. After expiry,
`observe_expired` measures favorable and adverse excursions from subsequent
finalized 5m bars visible at observation time. Gaps or ambiguous revisions fail
closed. Shadow observations carry no net-return claim and cannot be linked to
an actual trade. Shadow performance has no path to promotion. Holdout remains
locked and F2-B remains closed. Macro and sentiment intelligence and the
WebSocket Sentinel remain deferred.
