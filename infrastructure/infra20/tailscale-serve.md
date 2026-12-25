# QUANT INFRA-2.0 — Tailscale Serve Private HTTPS & Mandatory Auth Guide

## 1. Architecture & Security Invariants

1. **Loopback-only backend:** `quant-api-observer.service` binds strictly to `127.0.0.1:8765` with `--pilot-observer --require-auth --api-token-env QUANT_API_TOKEN`.
2. **Private tailnet ingress ONLY (never public Funnel):** Use **Tailscale Serve** (`tailscale serve`) to terminate HTTPS inside your private tailnet and forward to `http://127.0.0.1:8765`. **NEVER** enable `tailscale funnel`.
3. **Defense-in-depth mandatory Bearer auth:**
   - Application layer (`--require-auth --api-token-env QUANT_API_TOKEN`): rejects every unauthenticated request to protected `/v1/*` endpoints with `401 BEARER_REQUIRED`, even on loopback, and refuses to start if `QUANT_API_TOKEN` is unset or empty.
   - Proxy-header fail-closed guard (`quant_api/auth.py`): even if an operator accidentally omits `--require-auth` or `QUANT_API_TOKEN`, any request carrying reverse-proxy/Tailscale forwarding headers (`X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `Forwarded`, `Tailscale-User-Login`, `Tailscale-User-Name`, `X-Real-IP`) without a valid `Authorization: Bearer <token>` is **hard-rejected with `401 BEARER_REQUIRED`**.
4. **Single-writer separation:** `quant-pilot-burnin.service` holds the exclusive execution writer lease; `quant-api-observer.service` runs with `--pilot-observer` (`execution_worker=None`) and queues `/v1/commands` in `terminal/terminal_app.sqlite`.

---

## 2. Tailnet ACL Restriction Guidance

Restrict tailnet access to port `443` on the QUANT VPS tag so only your explicitly authorized personal devices (e.g., personal Android phone, workstation, and external heartbeat runner) can reach the Serve endpoint:

```json
{
  "tagOwners": {
    "tag:quant-vps": ["autogroup:admin"],
    "tag:quant-client": ["autogroup:admin"]
  },
  "acls": [
    {
      "action": "accept",
      "src": ["tag:quant-client"],
      "dst": ["tag:quant-vps:443"]
    }
  ]
}
```

- Do **not** grant `autogroup:member` or `*` access to `tag:quant-vps:443`.
- Keep SSH administration separated from `tag:quant-client` where possible.

---

## 3. Enabling Tailscale Serve (Private Tailnet HTTPS)

On the VPS (after `quant-api-observer.service` is running on `127.0.0.1:8765`):

```bash
# Configure private tailnet HTTPS proxy to loopback quant-api
tailscale serve --bg https / http://127.0.0.1:8765

# Inspect active serve configuration and confirm Funnel is OFF
tailscale serve status
```

To tear down Tailscale Serve:

```bash
tailscale serve reset
```

---

## 4. Mandatory Post-Deploy Auth & Proxy Verification

Replace `<VPS_HOST>` with your MagicDNS hostname (e.g. `quant-vps.tail12345.ts.net`) and load `QUANT_API_TOKEN` into your shell environment (never commit tokens to Git or pass them in systemd `ExecStart`).

### 4.1 Verify `/v1/health` reports `BEARER_TOKEN` and `SIMULATION`

```bash
curl -fsS "https://<VPS_HOST>/v1/health" | python3 -m json.tool
# Expect HTTP 200 with:
#   "liveness": "OK"
#   "auth_mode": "BEARER_TOKEN"
#   "trade_mode": "SIMULATION"
```

### 4.2 Negative Test: Unauthenticated Proxied Request MUST Return `401`

```bash
# Protected REST endpoint via Tailscale Serve without Bearer header -> MUST be 401
HTTP_CODE=$(curl -sS -o /tmp/unauth_ops.json -w "%{http_code}" "https://<VPS_HOST>/v1/ops")
echo "Unauthenticated /v1/ops status: $HTTP_CODE"
test "$HTTP_CODE" -eq 401
cat /tmp/unauth_ops.json
# Expect: {"freshness_status":"UNAVAILABLE","reason":"BEARER_REQUIRED",...}

# Protected SSE stream via Tailscale Serve without Bearer header -> MUST be 401
HTTP_CODE=$(curl -sS -o /dev/null -w "%{http_code}" "https://<VPS_HOST>/v1/events")
test "$HTTP_CODE" -eq 401

# Query-string token attempt -> MUST be 401 QUERY_TOKEN_FORBIDDEN
HTTP_CODE=$(curl -sS -o /dev/null -w "%{http_code}" "https://<VPS_HOST>/v1/ops?token=leaked")
test "$HTTP_CODE" -eq 401
```

### 4.3 Negative Test: Loopback Request with Proxy Header MUST Return `401`

```bash
HTTP_CODE=$(curl -sS -o /dev/null -w "%{http_code}" \
  -H "Tailscale-User-Login: owner@example.com" \
  -H "X-Forwarded-For: 100.64.0.10" \
  "http://127.0.0.1:8765/v1/ops")
test "$HTTP_CODE" -eq 401
```

### 4.4 Positive Test: Authenticated Request MUST Return `200`

```bash
HTTP_CODE=$(curl -sS -o /tmp/auth_ops.json -w "%{http_code}" \
  -H "Authorization: Bearer ${QUANT_API_TOKEN}" \
  "https://<VPS_HOST>/v1/ops")
echo "Authenticated /v1/ops status: $HTTP_CODE"
test "$HTTP_CODE" -eq 200
python3 -m json.tool /tmp/auth_ops.json
```

### 4.5 External Dead-Man Heartbeat Verification

Run the pure-stdlib external heartbeat monitor from an independent tailnet host (e.g. cron/systemd timer every 5 minutes):

```bash
QUANT_API_TOKEN="${QUANT_API_TOKEN}" python3 infrastructure/infra20/quant_external_heartbeat.py \
  --base-url "https://<VPS_HOST>" \
  --max-stale-sec 900 \
  --max-lag-slots 12 \
  --json
```

Exit code `0` indicates healthy liveness, fresh `pilot_burnin.updated_ms`, `cursor_lag_slots <= 12`, and `consecutive_errors == 0`. Non-zero exit codes (`2`–`7`) indicate specific failure classes suitable for external alerting.
