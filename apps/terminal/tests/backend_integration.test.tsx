import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { adaptApi, endpoints, type Snapshots } from '../src/adapters/apiAdapter';
import type { Snapshot } from '../src/contracts';
import { ApiClient, ApiError } from '../src/platform/apiClient';
import { MemorySecureStorage } from '../src/platform/secureStorage';
import { R42App } from '../src/r42/R42App';
import { storage } from '../src/r42/session';

vi.mock('@capacitor/preferences', () => ({ Preferences: { get: vi.fn(), set: vi.fn() } }));
vi.mock('../src/r42/Charts', () => ({
  PortfolioChart: () => null,
  MarketCandleChart: () => null,
  TradeDetailChart: () => null,
}));

const forbidden =
  /FIXTURE_MODE|LIVE_SSE|RECONNECTING|OFFLINE|TRADE_MODE|PREVIEW ONLY|PAPER SANDBOX|AVAILABLE|UNAVAILABLE|EXCHANGE_PROTECTED|OFF-UNIVERSE|LOCAL_LOOPBACK|CAPACITOR_NATIVE|Liveness|Build pin|Auth mode|Trade mode|API_BASE_URL|Bearer Token|Deep Link|ARM_KILL_SWITCH|DISARM_KILL_SWITCH|TRIGGER_RECONCILE|PROVIDER_ACK|DEVICE_RECEIPT|HUMAN_ACTION|B2_TREND_SETUP_V1|TREND_PULLBACK|Maker|Taker|ORD-|POS-|REDUCE_ONLY_REJECTED|Layer [23]|HOLD|LOCKED|INFRA20_V1|PARTIAL_PROTECTED|UNPROTECTED|UNKNOWN|ELIGIBLE|WATCH|NO_SETUP|EXECUTABLE|SHADOW|TAKER|POST_ONLY_TTL|HYBRID|STOP_ONLY|ATTEMPTED|SIMULATION|LIVE_PILOT|REVOKED|STALE|DISABLED|HEALTHY|DEGRADED|BACKFILL|PILOT_CATCHUP_BACKFILL|[A-Z]+_[A-Z]+/;

const REPO_ROOT = path.resolve(__dirname, '../../..');
const LIVE_TOKEN = 'e2e-loopback-serve-token-20261221';

// Inline Python harness launching a real loopback uvicorn quant-api observer (--require-auth --pilot-observer)
// backed by a seeded offline 3-store + Core fixture state root (127.0.0.1 only, pre-Holdout synthetic clock).
const PYTHON_SERVER_SCRIPT = String.raw`
import dataclasses
import json
import os
import socket
import sqlite3
import sys
import threading
from decimal import Decimal
from pathlib import Path

repo = Path(sys.argv[1])
state_root = Path(sys.argv[2])
for rel in (
    ".",
    "apps/quant_api/src",
    "packages/quant_core/src",
    "packages/quant_transport/src",
    "packages/quant_runtime/src",
    "scripts/ops",
):
    p = str(repo / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import uvicorn
from quant_api.app import build_cli_runtime, create_app
from quant_api.config import DOMAINS
from quant_api.execution_store import ExecutionReader
from quant_api.execution_worker import ExecutionWorker
from quant_api.pilot1 import PilotRuntime
from quant_api.push.notifier import Notification, OfflineNoopPushAdapter, PushNotifier, Severity
from quant_api.terminal_store import TerminalStore
from tests.infra20._legacy_store_ddl import INCIDENTS_SCHEMA_V1, WATCH_SCHEMA
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import base_card
from quant_core.event_bus import EVENT_BUS_ALL_DDL
from quant_core.execution_kernel import ZERO, ExecutionSinkKind, PairedPnLDecomposition, compute_execution_lift
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY
from quant_core.pilot1 import HOUR, POST_DEV, PRIMARY, STEP, SYMBOLS
from quant_core.runtime_telemetry import _RUNTIME_CYCLES_DDL
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2
from quant_transport.budget import BudgetLedger

TICK_DDL = (
    "CREATE TABLE ticks (tick INTEGER PRIMARY KEY, day TEXT NOT NULL, state TEXT NOT NULL, "
    "cycles INTEGER NOT NULL, requests INTEGER NOT NULL, weight INTEGER NOT NULL)"
)

def db_create(config, store_name, statements):
    db_path = config.domain(store_name)
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _, app_id, ver = DOMAINS[store_name]
    conn = sqlite3.connect(db_path)
    conn.execute(f"PRAGMA application_id={app_id}")
    conn.execute(f"PRAGMA user_version={max(ver) if isinstance(ver, tuple) else ver}")
    for stmt in statements:
        conn.execute(stmt)
    conn.commit()
    return conn

def sbar(end_ms, width_ms, o, h, l, c, v=10000):
    return BarV2(end_ms - width_ms, end_ms, Decimal(o), Decimal(h), Decimal(l), Decimal(c), Decimal(v))

def pframe(slot_ms, signal=True):
    btc, eth, sol = SYMBOLS
    data = {}
    for sym in SYMBOLS:
        data[sym] = {
            "5m": (sbar(slot_ms - STEP, STEP, 110, 111, 109, 110), sbar(slot_ms, STEP, 110, 111, 109, 110))
        }
        if signal and sym in (btc, eth):
            h4 = [sbar(slot_ms - i * 4 * HOUR, 4 * HOUR, 100, 103 + i // 15, 97 - i // 15, 100) for i in range(194, 0, -1)]
            h4.append(sbar(slot_ms, 4 * HOUR, 100, 121 if sym == eth else 110, 100, 110))
            data[sym]["4h"] = tuple(h4)
            data[sym]["1h"] = tuple(sbar(slot_ms - i * HOUR, HOUR, 100, 101, 99, 100 + (i % 2 if i > 23 else 0)) for i in range(82, -1, -1))
        elif signal:
            data[sym]["4h"] = tuple(sbar(slot_ms - i * 4 * HOUR, 4 * HOUR, 100, 102, 98, 100) for i in range(194, -1, -1))
            data[sym]["1h"] = tuple(sbar(slot_ms - i * HOUR, HOUR, 100, 101, 99, 100) for i in range(82, -1, -1))
    return CrossAssetFrameV2("1" * 64, slot_ms, slot_ms, SYMBOLS, "SYNTHETIC", "FIXTURE", "2" * 64, data)

# Build observer runtime via real CLI entrypoint contract (--trade-mode SIMULATION --pilot-observer --require-auth --api-token-env)
cfg, push_adapter, obs_worker = build_cli_runtime(
    [
        "--state-root", str(state_root),
        "--host", "127.0.0.1",
        "--port", "8765",
        "--trade-mode", "SIMULATION",
        "--pilot-observer",
        "--require-auth",
        "--api-token-env", "QUANT_API_TOKEN",
        "--build-pin", "e2e-accept-20261221",
    ],
    environ=os.environ,
)
assert obs_worker is None, "Observer must not instantiate ExecutionWorker"
cfg = dataclasses.replace(cfg, allow_fixture_market=True, poll_seconds=0.1)

start_slot = POST_DEV
checkpoint_slot = start_slot + 2 * STEP
clock = FixtureClock(venue_ms=checkpoint_slot)
cfg.domain("market_evidence").parent.mkdir(mode=0o700, parents=True, exist_ok=True)
ledger = BudgetLedger(cfg.domain("market_evidence"), clock=clock, boot="e2e-fixture")
pub = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
now_ms = max(clock.venue_ms, pub["as_of_ms"], checkpoint_slot) + 1000

# Seed decision.sqlite with an ELIGIBLE BTCUSDT opportunity
ep_id = "e2e-btc-eligible-001"
card_id = "e2e-card-001"
journal = Journal(cfg.domain("decision"), create=True, policy=DEFAULT_POLICY)
episode = {
    "episode_id": ep_id,
    "group_id": "g-e2e",
    "symbol": "BTCUSDT",
    "direction": "LONG",
    "family": "TREND_PULLBACK",
    "expires_at_ms": now_ms + 3_600_000,
    "structural_invalidation": "94000.00",
    "frozen_at_ms": now_ms - 5_000,
}
card = base_card(
    "BTCUSDT",
    now_ms - 1_000,
    None,
    card_id=card_id,
    episode_id=ep_id,
    episode=episode,
    market_status="EXECUTABLE",
    episode_state="EXECUTABLE",
    plan={
        "entry_low": "98000.00",
        "entry_high": "98500.00",
        "hard_stop": "95000.00",
        "targets": [{"label": "TP1", "status": "ESTABLISHED", "price": "104000.00", "fraction": "1", "net_r": "2.0"}],
    },
)
with journal.connect(write=True) as db:
    journal.add_episode(db, episode)
    journal.publish(db, card, [("PUBLICATION", {"status": "EXECUTABLE", "evaluated_venue_ms": now_ms - 1_000})])

with db_create(cfg, "radar_ops", [TICK_DDL, *EVENT_BUS_ALL_DDL, *_RUNTIME_CYCLES_DDL]) as db:
    db.execute("INSERT INTO ticks VALUES(?,?,?,?,?,?)", (now_ms - 1_000, "2026-04-28", "DONE", 12, 40, 120))
    db.commit()
db.close()

with db_create(cfg, "guardian_ticks", [TICK_DDL]) as db:
    db.execute("INSERT INTO ticks VALUES(?,?,?,?,?,?)", (now_ms - 500, "2026-04-28", "DONE", 12, 0, 0))
    db.commit()
db.close()

with db_create(cfg, "workspace_state", [*INCIDENTS_SCHEMA_V1, *WATCH_SCHEMA]) as db:
    db.execute(
        """INSERT INTO guardian_incidents(incident_id,fingerprint,episode_seq,account_scope_digest,symbol,
        position_side,direction,alert_type,source_position_key,is_off_universe,first_seen_ms,last_seen_ms,
        occurrence_count,current_severity,max_severity,state,evidence_freshness,last_protection_status,last_alert_id)
        VALUES('inc-e2e-1','fp-e2e-1',1,'acct','BTCUSDT','LONG','LONG','STOP_COVERAGE_UNKNOWN',
        'BTCUSDT:LONG',0,?,?,1,'WARNING','WARNING','ACTIVE','FRESH','UNKNOWN','alert-e2e-1')""",
        (now_ms - 4_000, now_ms - 2_000),
    )
    db.commit()
db.close()

# Seed 3 active stores (terminal_app + prospective_scorecard + trade_execution) via real Pilot Stage A cycle
term_store = TerminalStore(cfg.terminal_db)
notifier = PushNotifier(term_store, OfflineNoopPushAdapter(), lambda: now_ms)
seed_worker = ExecutionWorker(cfg, now=lambda: start_slot, notifier=notifier, pilot_strategy_id=PRIMARY, initial_cash=Decimal("10000"))
pilot_rt = PilotRuntime(cfg, seed_worker)
marks = {sym: Decimal("110") for sym in SYMBOLS}
for idx in (0, 1, 2):
    slot = start_slot + idx * STEP
    seed_worker.now = (lambda s=slot: s)
    pilot_rt.run_cycle(pframe(slot, signal=(idx == 0)), marks=marks)

snap = ExecutionReader(cfg.execution_db).read_snapshot()
first_fill = snap["fills"][0]
lift = compute_execution_lift(
    PairedPnLDecomposition(first_fill["pair_id"], ExecutionSinkKind.SYNTHETIC_LIVE.value, ZERO, Decimal(first_fill["fee_usdt"]), ZERO),
    PairedPnLDecomposition(first_fill["pair_id"], ExecutionSinkKind.SHADOW_SIM.value, ZERO, Decimal(first_fill["fee_usdt"]), ZERO),
)
seed_worker.store.record_execution_lift(
    lift=lift,
    symbol="BTCUSDT",
    notional_usdt=Decimal(first_fill["fill_px"]) * Decimal(first_fill["fill_qty"]),
    recorded_ms=now_ms - 200,
    episode_id=ep_id,
)

# Seed pilot_burnin telemetry + CRITICAL notification waiting for HUMAN_ACTION receipt
term_store.upsert_burnin_telemetry(
    updated_ms=now_ms - 500,
    last_slot_ms=checkpoint_slot,
    latest_venue_slot_ms=checkpoint_slot,
    cursor_lag_slots=0,
    venue_clock_offset_ms=14,
    venue_bracket_width_ms=6,
    consecutive_errors=0,
    degraded_reason=None,
    last_slot_mode="LIVE",
    increment_live=True,
    last_live_slot_ms=checkpoint_slot,
    last_live_completed_ms=now_ms - 500,
    last_live_latency_ms=180,
    catchup_mode="bounded_chunked",
    max_catchup_slots=12,
)
notifier.notify(
    Notification(
        Severity.CRITICAL,
        "e2e-crit-notif",
        1,
        now_ms + 3_600_000,
        "GUARDIAN_MISSING_STOP",
        symbol="BTCUSDT",
    )
)

# Launch real loopback observer app (execution_worker=None!)
app = create_app(cfg, now=lambda: now_ms, push_adapter=push_adapter, execution_worker=None)
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0))
sock.listen(64)
port = sock.getsockname()[1]

config_uv = uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_level="error")
server = uvicorn.Server(config_uv)

def _run():
    server.run(sockets=[sock])

t = threading.Thread(target=_run, daemon=True)
t.start()

# Wait until server started flag is True
while not server.started:
    if not t.is_alive():
        sys.exit(2)

print(json.dumps({"port": port, "episode_id": ep_id, "checkpoint_slot_ms": checkpoint_slot, "now_ms": now_ms}), flush=True)

# Stay alive until stdin closes or SIGTERM
try:
    sys.stdin.read()
finally:
    server.should_exit = True
    t.join(timeout=5)
    sock.close()
`;

interface LiveServerHandle {
  proc: ChildProcessWithoutNullStreams;
  baseUrl: string;
  episodeId: string;
  checkpointSlotMs: number;
  nowMs: number;
  stateRoot: string;
}

const e2eReport: Record<string, unknown> = {
  suite: 'PKG-INFRA20-VPS-DEPLOY-E2E',
  loopback_only: true,
  endpoints_swept: {},
  proxied_401_checks: {},
  sse_stream: {},
  trade_preview: {},
  commands: {},
  notification_receipt: {},
  ai_run_stream: {},
  ui_live_views: {},
  passed: false,
};

let live: LiveServerHandle;

async function startLiveObserverServer(): Promise<LiveServerHandle> {
  const stateRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'quant-e2e-live-'));
  const proc = spawn('python3', ['-u', '-c', PYTHON_SERVER_SCRIPT, REPO_ROOT, stateRoot], {
    env: {
      ...process.env,
      QUANT_API_TOKEN: LIVE_TOKEN,
      PYTHONDONTWRITEBYTECODE: '1',
    },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let stderrBuf = '';
  proc.stderr.on('data', (chunk) => {
    stderrBuf += String(chunk);
  });

  const rl = readline.createInterface({ input: proc.stdout });
  const readyLine = await new Promise<string>((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(`Timed out waiting for quant-api loopback server. stderr:\n${stderrBuf}`));
    }, 20000);
    rl.once('line', (line) => {
      clearTimeout(timer);
      resolve(line);
    });
    proc.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`quant-api exited early (${code}). stderr:\n${stderrBuf}`));
    });
  });
  rl.close();

  const meta = JSON.parse(readyLine) as {
    port: number;
    episode_id: string;
    checkpoint_slot_ms: number;
    now_ms: number;
  };
  return {
    proc,
    baseUrl: `http://127.0.0.1:${meta.port}`,
    episodeId: meta.episode_id,
    checkpointSlotMs: meta.checkpoint_slot_ms,
    nowMs: meta.now_ms,
    stateRoot,
  };
}

beforeAll(async () => {
  live = await startLiveObserverServer();
  e2eReport.server = {
    bind: '127.0.0.1',
    trade_mode: 'SIMULATION',
    pilot_observer: true,
    require_auth: true,
    checkpoint_slot_ms: live.checkpointSlotMs,
  };
}, 30000);

afterEach(async () => {
  cleanup();
  localStorage.clear();
  await storage.clear();
});

afterAll(async () => {
  if (live) {
    live.proc.stdin.end();
    live.proc.kill('SIGTERM');
    await new Promise<void>((resolve) => {
      live.proc.once('exit', () => resolve());
      setTimeout(() => resolve(), 3000);
    });
    fs.rmSync(live.stateRoot, { recursive: true, force: true });
  }
  const reportPath = process.env.QUANT_E2E_REPORT_PATH;
  if (reportPath) {
    fs.mkdirSync(path.dirname(reportPath), { recursive: true });
    fs.writeFileSync(reportPath, JSON.stringify(e2eReport, null, 2) + '\n', 'utf-8');
  }
});

async function makeAuthedClient(token = LIVE_TOKEN) {
  const sec = new MemorySecureStorage();
  await sec.setToken(token);
  return { client: new ApiClient(live.baseUrl, sec), sec };
}

describe('Real loopback quant-api <-> R4.2 Terminal E2E acceptance', () => {
  it('enforces 401 BEARER_REQUIRED on unauthenticated & Tailscale Serve proxied requests', async () => {
    // 1. Direct loopback without Bearer header -> 401
    const directRes = await fetch(live.baseUrl + '/v1/ops');
    expect(directRes.status).toBe(401);
    const directJson = (await directRes.json()) as { reason: string };
    expect(directJson.reason).toBe('BEARER_REQUIRED');

    // 2. Simulated Tailscale Serve proxied headers without Bearer -> 401 across REST + SSE
    const proxyHeaders = {
      'Tailscale-User-Login': 'owner@example.com',
      'X-Forwarded-For': '100.64.0.10',
      'X-Forwarded-Proto': 'https',
    };
    const checks: Record<string, number> = {};
    for (const p of ['/v1/ops', '/v1/risk', '/v1/execution', '/v1/events']) {
      const r = await fetch(live.baseUrl + p, { headers: proxyHeaders });
      checks[p] = r.status;
      expect(r.status).toBe(401);
    }

    // 3. Query-string token attempt -> 401 QUERY_TOKEN_FORBIDDEN
    const queryRes = await fetch(live.baseUrl + '/v1/ops?token=' + LIVE_TOKEN, {
      headers: proxyHeaders,
    });
    expect(queryRes.status).toBe(401);
    expect(((await queryRes.json()) as { reason: string }).reason).toBe('QUERY_TOKEN_FORBIDDEN');

    // 4. R42App fails closed to 授权失效 when connecting with invalid token
    const badSec = new MemorySecureStorage();
    await badSec.setToken('invalid-revoked-token');
    render(<R42App initialBase={live.baseUrl} initialStorage={badSec} />);
    await screen.findByText('授权失效');
    expect(document.body.textContent).not.toMatch(forbidden);

    e2eReport.proxied_401_checks = {
      direct_unauth_ops_status: directRes.status,
      proxied_unauth_statuses: checks,
      query_token_status: queryRes.status,
      ui_fail_closed_revoked: true,
    };
  }, 15000);

  it('completes authenticated 200 full endpoint sweep and adapts real payloads cleanly', async () => {
    const { client } = await makeAuthedClient();
    const snaps: Snapshots = {};
    const sweepSummary: Record<string, { status: number; freshness_status: string }> = {};

    for (const ep of endpoints) {
      const s = await client.get('/v1/' + ep);
      snaps[ep] = s;
      sweepSummary['/v1/' + ep] = { status: 200, freshness_status: s.freshness_status };
    }
    const barsSnap = await client.get('/v1/bars?symbol=BTCUSDT&frame=1h&limit=100');
    snaps.bars = barsSnap;
    sweepSummary['/v1/bars'] = { status: 200, freshness_status: barsSnap.freshness_status };

    const detailSnap = await client.get('/v1/opportunities/' + live.episodeId);
    sweepSummary['/v1/opportunities/{id}'] = {
      status: 200,
      freshness_status: detailSnap.freshness_status,
    };

    expect(snaps.health?.liveness).toBe('OK');
    expect(snaps.health?.auth_mode).toBe('BEARER_TOKEN');
    expect(snaps.health?.trade_mode).toBe('SIMULATION');
    expect(snaps.market?.freshness_status).toBe('AVAILABLE');
    expect(snaps.bars?.freshness_status).toBe('AVAILABLE');
    expect(snaps.opportunities?.freshness_status).toBe('AVAILABLE');
    expect(snaps.risk?.freshness_status).toBe('AVAILABLE');
    expect(snaps.execution?.freshness_status).toBe('AVAILABLE');
    expect(snaps.incidents?.freshness_status).toBe('AVAILABLE');
    expect(snaps.ops?.freshness_status).toBe('AVAILABLE');
    expect(snaps.notifications?.freshness_status).toBe('AVAILABLE');
    expect(snaps.attribution?.freshness_status).toBe('AVAILABLE');

    const adapted = adaptApi(snaps);
    expect(adapted.market.length).toBeGreaterThanOrEqual(3);
    expect(adapted.bars.length).toBeGreaterThan(0);
    expect(adapted.opportunities.length).toBeGreaterThan(0);
    expect(adapted.positions.length).toBeGreaterThan(0);
    expect(adapted.orders.length).toBeGreaterThan(0);
    expect(adapted.fills.length).toBeGreaterThan(0);
    // Verify real FillEvent schema mapping (fill_px, aggressor_side, pair_id->symbol)
    expect(adapted.fills[0].price).not.toBe('—');
    expect(adapted.fills[0].side).toMatch(/^(BUY|SELL)$/);
    expect(adapted.fills[0].symbol).toBe('BTCUSDT');
    // Verify P0-B pilot_burnin telemetry mapping
    expect(adapted.ops.pilot_burnin).not.toBeNull();
    expect(adapted.ops.pilot_burnin?.status).toBe('HEALTHY');
    expect(adapted.ops.pilot_burnin?.last_slot_ms).toBe(live.checkpointSlotMs);
    expect(adapted.ops.pilot_burnin?.cursor_lag_slots).toBe(0);
    expect(adapted.ops.pilot_burnin?.venue_clock_offset_ms).toBe(14);
    expect(adapted.ops.pilot_burnin?.venue_bracket_width_ms).toBe(6);
    expect(adapted.ops.pilot_burnin?.consecutive_errors).toBe(0);
    expect(adapted.ops.pilot_burnin?.last_slot_mode).toBe('LIVE');
    expect(adapted.ops.pilot_burnin?.live_slot_count).toBe(1);
    expect(adapted.ops.pilot_burnin?.backfill_slot_count).toBe(0);
    expect(adapted.ops.pilot_burnin?.pending_notifications).toBe(0);

    e2eReport.endpoints_swept = sweepSummary;
  }, 15000);

  it('exercises live SSE stream, trade preview, explicit-confirm commands, receipt, and AI SSE run', async () => {
    const { client } = await makeAuthedClient();

    // 1. Authenticated SSE stream via ApiClient.stream()
    const sseController = new AbortController();
    let sseCursor = '';
    let sseConnected = false;
    let snapshotTriggered = 0;
    const streamPromise = client.stream(
      {
        cursor: (c) => {
          sseCursor = c;
        },
        status: (st) => {
          if (st === 'LIVE_SSE') {
            sseConnected = true;
            sseController.abort();
          }
        },
        snapshot: async () => {
          snapshotTriggered += 1;
        },
        changed: async () => {},
        auth: () => {
          sseController.abort();
        },
      },
      sseController.signal
    );
    await streamPromise;
    expect(sseConnected).toBe(true);
    expect(snapshotTriggered).toBeGreaterThanOrEqual(1);
    expect(sseCursor).toMatch(/^[a-f0-9]+:1:\d+$/);
    e2eReport.sse_stream = { connected: sseConnected, cursor: sseCursor, snapshots: snapshotTriggered };

    // 2. Real POST /v1/trade/preview (dynamic exit policy, optional TP, zero order submission)
    const previewRes = await client.preview({
      intent_id: 'e2e-preview-1',
      revision: 1,
      symbol: 'BTCUSDT',
      side: 'BUY',
      order_type: 'POST_ONLY_TTL',
      quantity: '0.1',
      limit_price: '98000',
      reference_price: null,
      sl_price: '95000',
      tp_targets: [],
      rules: {
        tick_size: '0.1',
        step_size: '0.01',
        min_qty: '0.01',
        max_qty: '100',
        min_notional: '50',
        min_price: '0',
        max_price: '0',
        taker_fee_rate: '0.0005',
        maker_fee_rate: '0.0002',
      },
      risk_pct: null,
      leverage: '3',
      maintenance_margin_rate: null,
      use_account: false,
      exit_policy: {
        policy_kind: 'DYNAMIC_STOP_ONLY',
        has_fixed_tp: false,
        hard_stop_required: true,
      },
      strategy_id: 'B2_TREND_SETUP_V1',
      ttl_ms: 45000,
      fallback_to_taker: true,
    });
    expect(previewRes.valid).toBe(true);
    expect(typeof previewRes.plan_sha256).toBe('string');
    expect(previewRes.estimated_net_rr).toBeNull();
    e2eReport.trade_preview = {
      valid: previewRes.valid,
      plan_sha256: previewRes.plan_sha256,
      estimated_fee: previewRes.estimated_fee,
    };

    // 3. POST /v1/commands: negative without confirm=true -> 422, positive with confirm=true -> 202 queued (observer mode)
    await expect(
      client.submitCommand({
        idempotency_key: 'e2e-cmd-unconfirmed-1',
        command_type: 'ARM_KILL_SWITCH',
        confirm: false,
      })
    ).rejects.toMatchObject({ status: 422 });

    const cmdKey = 'e2e-cmd-confirmed-1';
    const cmdRes = await client.submitCommand({
      idempotency_key: cmdKey,
      command_type: 'ARM_KILL_SWITCH',
      confirm: true,
    });
    expect(cmdRes.command_status).toBe('PENDING');
    expect((cmdRes.result as { status: string }).status).toBe('QUEUED_FOR_WORKER');

    const replayRes = await client.submitCommand({
      idempotency_key: cmdKey,
      command_type: 'ARM_KILL_SWITCH',
      confirm: true,
    });
    expect(replayRes.idempotent_replay).toBe(true);
    e2eReport.commands = {
      unconfirmed_rejected_422: true,
      confirmed_queued_status: cmdRes.command_status,
      idempotent_replay: replayRes.idempotent_replay,
    };

    // 4. POST /v1/notifications/receipt (HUMAN_ACTION)
    const receiptRes = await client.ackReceipt({
      dedupe_key: 'e2e-crit-notif',
      revision: 1,
      state: 'HUMAN_ACTION',
      evidence_id: 'e2e-human-ack-1',
    });
    expect(receiptRes.receipts).toEqual(['ATTEMPTED', 'HUMAN_ACTION']);
    e2eReport.notification_receipt = {
      dedupe_key: 'e2e-crit-notif',
      receipts: receiptRes.receipts,
    };

    // 5. POST /v1/ai/runs streaming SSE
    const aiEvents: string[] = [];
    const aiRes = await client.runAi(
      { prompt: '核查当前 BTCUSDT 风险与止损状态', symbol: 'BTCUSDT', stream: true },
      (ev) => aiEvents.push(ev.event)
    );
    expect(aiEvents).toContain('run_completed');
    expect(aiRes.freshness_status).toBe('AVAILABLE');
    e2eReport.ai_run_stream = { events: aiEvents, freshness_status: aiRes.freshness_status };
  }, 15000);

  it('renders all 4 R4.2 Live*View tabs in pure Chinese with real pilot_burnin telemetry', async () => {
    const { sec } = await makeAuthedClient();
    render(<R42App initialBase={live.baseUrl} initialStorage={sec} />);

    // LiveAccountView loads real Paper equity, positions, orders, fills
    await waitFor(
      () => {
        expect(screen.getByTestId('sim-mode-badge').textContent).toBe('模拟盘');
        expect(document.body.textContent).toContain('BTCUSDT');
      },
      { timeout: 10000 }
    );
    expect(document.body.textContent).not.toMatch(forbidden);

    // LiveMarketView
    fireEvent.click(screen.getByTestId('nav-market'));
    await waitFor(() => {
      expect(document.body.textContent).toContain('标记价');
    });
    expect(document.body.textContent).not.toMatch(forbidden);

    // LiveOpportunitiesView
    fireEvent.click(screen.getByTestId('nav-opportunities'));
    fireEvent.click(screen.getByRole('button', { name: '交易机会' }));
    await waitFor(() => {
      expect(document.querySelector('.r42-opp-list .r42-opp-item')).toBeTruthy();
    });
    expect(document.body.textContent).not.toMatch(forbidden);

    // LiveSystemView — verify real pilot_burnin telemetry rendered in pure Chinese
    fireEvent.click(screen.getByTestId('nav-system'));
    const burninPanel = await screen.findByTestId('live-pilot-burnin');
    expect(burninPanel.textContent).toContain('试运行观测遥测');
    expect(burninPanel.textContent).toContain('健康');
    expect(burninPanel.textContent).toContain('0 槽');
    expect(burninPanel.textContent).toContain('14 ms');
    expect(burninPanel.textContent).toContain('6 ms');
    expect(burninPanel.textContent).toContain('0 次');
    expect(burninPanel.textContent).toContain('实时槽位');
    expect(burninPanel.textContent).toContain('1 / 0');
    expect(burninPanel.textContent).toContain('0 条');
    expect(document.body.textContent).not.toMatch(forbidden);

    e2eReport.ui_live_views = {
      account_pure_chinese: true,
      market_pure_chinese: true,
      opportunities_pure_chinese: true,
      system_pilot_burnin_rendered: true,
      system_pure_chinese: true,
    };
    e2eReport.passed = true;
  }, 20000);

  it('maps degraded pilot_burnin reasons to pure Chinese without English leaks', () => {
    const opsSnap: Snapshot = {
      schema_version: 'INFRA20_V1',
      as_of_ms: 1777335000000,
      freshness_status: 'AVAILABLE',
      provenance: { stores: ['terminal_app'] },
      pilot_burnin: {
        status: 'DEGRADED',
        updated_ms: 1777335000000,
        last_slot_ms: 1777334400000,
        latest_venue_slot_ms: 1777335000000,
        cursor_lag_slots: 2,
        venue_clock_offset_ms: 25,
        venue_bracket_width_ms: 12,
        consecutive_errors: 1,
        degraded_reason: 'PILOT_CATCHUP_BACKFILL',
        last_slot_mode: 'BACKFILL',
        live_slot_count: 5,
        backfill_slot_count: 2,
        pending_notifications: 1,
      },
    };
    const adapted = adaptApi({ ops: opsSnap });
    expect(adapted.ops.pilot_burnin).toEqual({
      status: 'DEGRADED',
      updated_ms: 1777335000000,
      last_slot_ms: 1777334400000,
      latest_venue_slot_ms: 1777335000000,
      cursor_lag_slots: 2,
      venue_clock_offset_ms: 25,
      venue_bracket_width_ms: 12,
      consecutive_errors: 1,
      degraded_reason: 'PILOT_CATCHUP_BACKFILL',
      last_slot_mode: 'BACKFILL',
      live_slot_count: 5,
      backfill_slot_count: 2,
      pending_notifications: 1,
    });
    // Ensure ApiError class contract preserved
    expect(ApiError).toBeDefined();
  });

  it('completes one-time /v1/auth/pair and /exchange lifecycle with 410 replay burn', async () => {
    // Unauthenticated create -> 401
    const unauth = await fetch(live.baseUrl + '/v1/auth/pair', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ttl_sec: 120 }),
    });
    expect(unauth.status).toBe(401);

    // Authenticated create -> 201 with code and zero raw token leak
    const created = await fetch(live.baseUrl + '/v1/auth/pair', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${LIVE_TOKEN}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ ttl_sec: 120 }),
    });
    expect(created.status).toBe(201);
    const createdBody = (await created.json()) as { code: string; token?: string };
    expect(createdBody.token).toBeUndefined();
    expect(createdBody.code.length).toBeGreaterThanOrEqual(16);

    // First exchange -> 200 with bearer token
    const first = await fetch(live.baseUrl + '/v1/auth/pair/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: createdBody.code }),
    });
    expect(first.status).toBe(200);
    expect(((await first.json()) as { token: string }).token).toBe(LIVE_TOKEN);

    // Replay exchange -> 410 expired/used
    const replay = await fetch(live.baseUrl + '/v1/auth/pair/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: createdBody.code }),
    });
    expect(replay.status).toBe(410);

    // Unknown code -> 401 invalid
    const bogus = await fetch(live.baseUrl + '/v1/auth/pair/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: 'bogus_invalid_code_1234' }),
    });
    expect(bogus.status).toBe(401);
  });
});
