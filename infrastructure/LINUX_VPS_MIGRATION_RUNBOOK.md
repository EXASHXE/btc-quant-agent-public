# Linux VPS Deployment & Infra 2.0 Migration Runbook

## 1. Executive Summary & Safety Defaults

To ensure 24/7 uninterrupted monitoring without laptop standby gaps or regional proxy issues (`HTTP 451`), deploy the Infra 2.0 single-writer architecture on a dedicated Linux VPS in a non-restricted region.

All templates in `infrastructure/infra20/` preserve fail-closed safety defaults:
- `TRADE_MODE=DISABLED` in env templates; `SIMULATION` only in systemd templates (zero live venue orders).
- `quant-api-observer.service` binds strictly to `127.0.0.1:8765` with `--pilot-observer --require-auth --api-token-env QUANT_API_TOKEN`.
- `quant-pilot-burnin.service` holds the exclusive SQLite writer lease (`pilot1_burnin.lock.sqlite`) and omits `--allow-holdout-warmup` by default.
- Remote ingress terminates exclusively inside a private tailnet via Tailscale Serve (never public Funnel); see [tailscale-serve.md](infra20/tailscale-serve.md).

---

## 2. Host Requirements

- **CPU**: 2 vCPUs minimum
- **RAM**: 4 GB minimum (8 GB recommended for parallel offline research)
- **Storage**: 50 GB NVMe SSD minimum
- **OS**: Ubuntu 22.04 LTS, Ubuntu 24.04 LTS, or Debian 12
- **Region**: Non-US egress IP (e.g., Frankfurt, London, Tokyo, Singapore, Helsinki)

---

## 3. Repository & Virtual Environment Setup

Perform deployment steps manually as the dedicated `quant` system user (do not mutate host `systemctl` or production state automatically without Owner approval):

```bash
# Install pure-stdlib Core Base and Infra 2.0 API into /opt/quant/venv
python3 -m venv /opt/quant/venv
source /opt/quant/venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e packages/quant_transport -e packages/quant_core -e packages/quant_runtime -e apps/quant_api

# Verify installed CLI entry points and Core health
python -m pip check
quant doctor
quant-api --help
quant-pilot1-burnin --help
quant-execution-worker --help
```

---

## 4. Offline Pre-Deployment Rehearsals

Run all offline verification checks before touching host services (zero production mutations, zero network access):

```bash
# L0 structural & HOLD gate
python3 scripts/qa/run_l0_gate.py --json

# Offline VPS preflight & 3-store SQLite backup/restore rehearsal
python3 infrastructure/infra20/rehearse_vps_restore.py \
  --service-file infrastructure/infra20/quant-api-observer.service \
  --tailscale-doc infrastructure/infra20/tailscale-serve.md \
  --infra-dir infrastructure/infra20

# Offline clean-cache S2 exogenous upgrade rehearsal
python3 infrastructure/infra20/rehearse_s2_clean_cache_upgrade.py
```

When auditing an existing read-only state root or S2 cache, pass `--state-root <path>` to `rehearse_vps_restore.py` or `--audit-cache <path>` to `rehearse_s2_clean_cache_upgrade.py`.

---

## 5. Environment Files & Systemd Unit Templates

Copy the example environment templates outside the repository with mode `0600` (never commit real secrets to Git):

- `infrastructure/infra20/env.example/api.env.example` -> `/etc/quant/api.env` (set `QUANT_API_TOKEN`)
- `infrastructure/infra20/env.example/pilot.env.example` -> `/etc/quant/pilot.env` (optional `QUANT_NTFY_*` settings)

Install the host-agnostic systemd templates after adjusting user/paths as needed:

- `infrastructure/infra20/quant-pilot-burnin.service` -> `/etc/systemd/system/quant-pilot-burnin.service` (runs `python -m quant_api.pilot1_feed`)
- `infrastructure/infra20/quant-api-observer.service` -> `/etc/systemd/system/quant-api-observer.service` (runs `python -m quant_api.app`)

```bash
sudo chmod 0600 /etc/quant/api.env /etc/quant/pilot.env
sudo systemctl daemon-reload
sudo systemctl enable --now quant-pilot-burnin.service quant-api-observer.service
```

Configure private HTTPS ingress using [infrastructure/infra20/tailscale-serve.md](infra20/tailscale-serve.md):

```bash
tailscale serve --bg https / http://127.0.0.1:8765
tailscale serve status
```

---

## 6. Post-Deploy Verification & Continuous Health Monitoring

Verify `/v1/health`, negative auth controls (`401`), positive Bearer auth (`200`), and Tailscale Funnel=OFF with `infrastructure/infra20/preflight_vps_deploy.py`:

```bash
QUANT_API_TOKEN="${QUANT_API_TOKEN}" python3 infrastructure/infra20/preflight_vps_deploy.py \
  --base-url "https://<VPS_HOST>" \
  --loopback-url "http://127.0.0.1:8765" \
  --expect-upstream "http://127.0.0.1:8765"
```

Run the external dead-man heartbeat monitor from an independent tailnet host (e.g., every 5 minutes via cron or systemd timer):

```bash
QUANT_API_TOKEN="${QUANT_API_TOKEN}" python3 infrastructure/infra20/quant_external_heartbeat.py \
  --base-url "https://<VPS_HOST>" \
  --max-stale-sec 900 \
  --max-lag-slots 12 \
  --json
```

For physical Android `T1-T6` push qualification evidence auditing (strictly read-only against `terminal_app.sqlite`):

```bash
python3 infrastructure/infra20/qualify_android_t1_t6.py \
  --db /var/lib/quant/state/terminal/terminal_app.sqlite \
  --manifest <T1_T6_MANIFEST_JSON> \
  --output-dir <OUTPUT_DIR>
```

---

## 7. Rollback & Emergency Procedure

1. **Preserve SQLite integrity**: Stop `quant-api-observer.service` and `quant-pilot-burnin.service` before taking or restoring offline copies of `/var/lib/quant/state`.
2. **Isolate failures**: Use `preflight_vps_deploy.py` exit codes (`2`–`7`) and `quant_external_heartbeat.py` exit codes (`2`–`7`) alongside `systemctl status` / `journalctl -u quant-pilot-burnin.service -u quant-api-observer.service`.
3. **Verify backup/restore**: Run `infrastructure/infra20/rehearse_vps_restore.py --state-root <backup_dir>` before switching back to a restored state root.
4. **Never loosen safety gates**: Keep `TRADE_MODE=DISABLED` / `SIMULATION`, loopback-only bind (`127.0.0.1`), Tailscale Funnel=OFF, and `--allow-holdout-warmup` omitted unless explicitly authorized by the Owner.
