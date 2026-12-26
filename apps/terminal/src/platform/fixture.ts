import {
  allocationTotal, withinBudget, envelope,
  frames,
  unavailable,
  type AiRunInput,
  type AiStreamEvent,
  type CommandInput,
  type Freshness,
  type NotificationReceiptInput,
  type PreviewInput,
  type Snapshot,
} from '../contracts';
import type { DataClient } from './apiClient';
import { verifyExplicitConfirmation } from './confirmAction';
import recorded from './fixturePreview.json';

// Comparison only: all amounts and hashes below originate from pinned Core output.
function key(value: unknown): string {
  if (Array.isArray(value)) return '[' + value.map(key).join(',') + ']';
  if (value !== null && typeof value === 'object') {
    return (
      '{' +
      Object.entries(value)
        .filter(([, v]) => v !== undefined)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([k, v]) => JSON.stringify(k) + ':' + key(v))
        .join(',') +
      '}'
    );
  }
  return JSON.stringify(value);
}

// Fixed synthetic evidence only; never merged with live responses.
const now = 1797073200000;
const e = (data: Record<string, unknown>, status: Freshness = 'AVAILABLE'): Snapshot => ({
  schema_version: 'INFRA20_V1',
  as_of_ms: now,
  freshness_status: status,
  provenance: { stores: ['FIXTURE'] },
  ...data,
});

const markets = [
  ['BTCUSDT', '98426.80', '0.0001', '82416', '0.02'],
  ['ETHUSDT', '3357.10', '0.00008', '1284300', '0.04'],
  ['SOLUSDT', '217.36', '0.00012', '9285400', '0.08'],
  ['HYPEUSDT', '34.52', '0.00005', '14021', '0.11'],
  ['LINKUSDT', '21.80', '0.00003', '58462', '0.09'],
];

const opportunities = [
  ...markets.slice(0, 3).map(([symbol, price], i) => ({
    episode_id: 'fixture-' + i,
    symbol,
    revision: 1,
    direction: i === 1 ? 'SHORT' : 'LONG',
    market_status: 'WATCH',
    family: i === 2 ? 'EARLY_CONTINUATION' : 'TREND_PULLBACK',
    strategy_id: 'B2_TREND_SETUP_V1',
    strategy_version: '1',
    spec_sha256: 'b'.repeat(64),
    observation_mode: 'ELIGIBLE',
    exit_policy: {
      policy_kind: 'FIXED_TP_SL',
      has_fixed_tp: true,
      hard_stop_required: true,
      summary: 'FIXED_TP_SL',
    },
    execution_hint: { profile: 'TAKER', ttl_ms: null, fallback_to_taker: false },
    filter_meta: {},
    batch_sync_count: i === 1 ? 1 : 2,
    expiry_ms: now + 3600000,
    expired: false,
    as_of_ms: now,
    freshness_status: 'AVAILABLE',
    advisory_status: 'UNKNOWN',
    geometry: {
      entry_price: price,
      entry_low: price,
      entry_high: price,
      hard_stop: ['96500', '3425', '209'][i],
      targets: [{ label: 'TP1', price: ['101800', '3210', '233'][i], fraction: '1', net_r: '2.15' }],
    },
  })),
  {
    episode_id: 'fixture-shadow-v2-0',
    symbol: 'BTCUSDT',
    revision: 2,
    direction: 'LONG',
    market_status: 'WATCH',
    family: 'ENTRY_INTENT',
    strategy_id: 'MOCK_SHADOW_V2',
    strategy_version: '2.0.0',
    spec_sha256: 'd'.repeat(64),
    observation_mode: 'SHADOW_OBSERVATION',
    exit_policy: {
      policy_kind: 'DYNAMIC_X3',
      has_fixed_tp: false,
      hard_stop_required: true,
      summary: 'DYNAMIC_X3_STOP_PROTECTED',
    },
    execution_hint: { profile: 'POST_ONLY_TTL', ttl_ms: 45000, fallback_to_taker: true },
    filter_meta: { inference_status: 'EVALUATED', score: '1.42' },
    batch_sync_count: 2,
    expiry_ms: now + 7200000,
    expired: false,
    as_of_ms: now - 1000,
    freshness_status: 'AVAILABLE',
    advisory_status: 'UNKNOWN',
    geometry: {
      entry_price: '98426.80',
      hard_stop: '96500',
      targets: [],
    },
  },
];

const positions = [
  {
    symbol: 'BTCUSDT',
    side: 'LONG',
    position_qty: '0.116',
    entry_price: '96820.00',
    mark_price: '98426.80',
    unrealized_pnl_usdt: '186.42',
    notional_usdt: '11417.5088',
    liquidation_price: '71000',
    protection_status: 'EXCHANGE_PROTECTED',
    protective_orders: [{ category: 'NORMAL', stop_price: '95900.00' }],
    off_universe: false,
  },
  {
    symbol: 'ETHUSDT',
    side: 'SHORT',
    position_qty: '-0.550',
    entry_price: '3280.40',
    mark_price: '3357.10',
    unrealized_pnl_usdt: '-42.18',
    notional_usdt: '-1846.405',
    liquidation_price: '4800',
    protection_status: 'EXCHANGE_PROTECTED',
    protective_orders: [{ category: 'ALGO', stop_price: '3425.00' }],
    off_universe: false,
  },
  {
    symbol: 'XRPUSDT',
    side: 'BOTH',
    position_qty: '40',
    entry_price: '2.10',
    mark_price: '2.23',
    unrealized_pnl_usdt: '5.20',
    off_universe: true,
    protection_status: 'UNKNOWN',
    protective_orders: [],
  },
];

const db = Object.fromEntries(
  [
    'decision',
    'market_evidence',
    'radar_ops',
    'guardian_ticks',
    'prospective_scorecard',
    'account_context',
    'workspace_state',
  ].map((s) => [s, { status: 'AVAILABLE', size_bytes: 8192, read_only: true }])
);

// Synthetic strategy panel examples only. Kept out of production chunks.
const strategies = [
  { strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M', strategy_version: '1.0', qualification: 'QUALIFIED',
    dev_benchmark: { net_return_pct: '18.24', sharpe: '1.61', peak_dd_pct: '-6.42' } },
  { strategy_id: 'SP2_BALANCED_RB5_R1B_3M', strategy_version: '1.0', qualification: 'QUALIFIED',
    dev_benchmark: { net_return_pct: '24.12', sharpe: '1.44', peak_dd_pct: '-10.15' },
    forward_attribution: { shadow: { net_return_pct: '1.04' } } },
  { strategy_id: 'SP2_ALPHA_SC4_R1B_3M', strategy_version: '1.0', qualification: 'HOLD',
    dev_benchmark: { net_return_pct: '27.33', sharpe: '0.81', peak_dd_pct: '-23.18' } },
];
const qualified = (id: string) => strategies.some(s => s.strategy_id === id && s.qualification === 'QUALIFIED');

export class FixtureClient implements DataClient {
  constructor(private readonly tradeMode: 'DISABLED' | 'SIMULATION' = 'DISABLED') {}
  private allocations: Record<string,string> = { [strategies[0].strategy_id]: '1.00' };
  private modes: Record<string,string> = { [strategies[0].strategy_id]: 'ACTIVE', [strategies[1].strategy_id]: 'SHADOW' };
  private reloadRequired = false;
  private receiptStates = new Map<string, string[]>([
    ['fixture-crit-stop:1', ['ATTEMPTED', 'PROVIDER_ACK']],
  ]);
  private killSwitchArmed = false;
  private accountState = 'READY';

  async get(path: string): Promise<Snapshot> {
    if (path === '/v1/health') {
      return e({
        trade_mode: this.tradeMode,
        auth_mode: 'LOCAL_LOOPBACK',
        build_pin: 'FIXTURE',
        liveness: 'OK',
        databases: { ...db, trade_execution: { status: 'AVAILABLE', size_bytes: 4096, read_only: true } },
      });
    }
    if (path === '/v1/market') {
      return e({
        symbols: markets.map(([symbol, p, f, oi, spread]) =>
          e({
            symbol,
            mark: { markPrice: p, lastFundingRate: f, freshness_status: 'AVAILABLE' },
            quote: { spread_bps: spread, freshness_status: 'AVAILABLE' },
            open_interest: { openInterest: oi, freshness_status: 'AVAILABLE' },
            regimes: { '1d': 'TREND_UP', '4h': 'TREND_UP', '1h': 'TREND_UP', '15m': 'RANGE', '5m': 'RANGE' },
          })
        ),
      });
    }
    if (path === '/v1/opportunities') return e({ opportunities });
    if (path === '/v1/risk') {
      return e({
        account_state: this.accountState,
        kill_switch_armed: this.killSwitchArmed,
        active_risk_locks: this.killSwitchArmed
          ? [{ lock_type: 'MANUAL_REDUCE_ONLY', reason: 'FIXTURE_KILL_SWITCH' }]
          : [],
        daily_loss_utilization: {
          status: 'AVAILABLE',
          tier: 'D0',
          used_pct: '12.5',
          limit_pct: '3.5',
          day_start_nav_usdt: '15984.60',
          current_nav_usdt: '15914.60',
        },
        account: {
          total_equity_usdt: '15984.60',
          available_margin_usdt: '12785.23',
          gross_exposure_usdt: '13263.91',
          effective_leverage: '0.83',
        },
        positions,
        protection_sources: { normal: 'OK', algo: 'OK' },
        fixed_r: {
          per_trade_budget_usdt: '319.692',
          portfolio_budget_usdt: '959.076',
          remaining_portfolio_budget_usdt: '639.384',
          remaining_budget_status: 'FIXTURE',
        },
      });
    }
    if (path === '/v1/execution') {
      return e({
        trade_mode: this.tradeMode,
        worker_state: {
          trade_mode: this.tradeMode,
          account_state: this.accountState,
          kill_switch_armed: this.killSwitchArmed,
          daily_loss_tier: 'D0',
          daily_loss_used_pct: '12.5',
          daily_loss_limit_pct: '3.5',
          positions: [],
          open_orders: [],
          active_risk_locks: this.killSwitchArmed
            ? [{ lock_type: 'MANUAL_REDUCE_ONLY', reason: 'FIXTURE_KILL_SWITCH' }]
            : [],
        },
        fills: [],
        commands: [],
        execution_lift: {
          status: 'AVAILABLE',
          observed_minus_shadow_bps: '3.12',
          total_execution_lift_usdt: '4.85',
          sample_count: 2,
          double_count_guard_passed: true,
          records: [],
        },
      });
    }
    if (path === '/v1/incidents') {
      return e({
        incidents: [
          {
            incident_id: 'fixture-guardian',
            alert_type: 'STOP_COVERAGE_UNKNOWN',
            state: 'OPEN',
            current_severity: 'WARN',
            acknowledgment_status: 'UNKNOWN',
            last_seen_ms: now,
          },
        ],
      });
    }
    if (path === '/v1/ops') {
      return e({
        radar: e({ tick_state: 'OK', cycles: 21 }),
        guardian: e({ tick_state: 'OK', cycles: 14 }),
        execution_worker: e({ tick_state: this.accountState, account_state: this.accountState, trade_mode: this.tradeMode }),
        transport: { rate: '0.02', runs: 50, failures: 1, window_ms: 3600000 },
        databases: { ...db, trade_execution: { status: 'AVAILABLE', size_bytes: 4096, read_only: true } },
        strategy_catalog: strategies, strategy_states: { ...this.modes }, active_allocations: { ...this.allocations },
        shadow_writable: true, strategy_writable: this.tradeMode === 'SIMULATION', reload_required: this.reloadRequired,
        strategy_manifests: [
          { strategy_id: 'B2_TREND_SETUP_V1', strategy_version: '1', spec_sha256: 'b'.repeat(64), observation_mode: 'ELIGIBLE' },
          { strategy_id: 'MOCK_SHADOW_V2', strategy_version: '2.0.0', spec_sha256: 'd'.repeat(64), observation_mode: 'SHADOW_OBSERVATION' },
        ],
        ai: { calls_last_hour: 0, runs_last_hour: 0, tokens: null, token_usage_source: 'unknown', cost: null },
      });
    }
    if (path.startsWith('/v1/notifications')) {
      const states = this.receiptStates.get('fixture-crit-stop:1') || ['ATTEMPTED', 'PROVIDER_ACK'];
      const acked = states.includes('HUMAN_ACTION');
      const items = [
        {
          dedupe_key: 'fixture-crit-stop',
          revision: 1,
          expiry_ms: now + 3600000,
          severity: 'CRITICAL',
          attempts: 1,
          states,
          latest_state: states[states.length - 1],
          last_observed_ms: now,
          acknowledged: acked,
          unacknowledged_critical: !acked,
        },
      ];
      return e({
        notifications: path.includes('unacknowledged_critical=true') ? items.filter((i) => i.unacknowledged_critical) : items,
        unacknowledged_critical_count: items.filter((i) => i.unacknowledged_critical).length,
      });
    }
    if (path.startsWith('/v1/attribution')) {
      return e({
        components: {
          prospective_baseline: { status: 'AVAILABLE', count: 3, records: [{ sample_id: 'fixture-base-1', symbol: 'BTCUSDT', strategy_id: 'B2_TREND_SETUP_V1', outcome_status: 'PENDING' }] },
          shadow_v2_variant: { status: 'AVAILABLE', count: 1, records: [{ observation_id: 'fixture-sh-1', episode_id: 'fixture-shadow-v2-0', symbol: 'BTCUSDT', strategy_id: 'MOCK_SHADOW_V2', outcome_status: 'PENDING' }] },
          execution_lift: {
            status: 'AVAILABLE',
            observed_minus_shadow_bps: '3.12',
            total_execution_lift_usdt: '4.85',
            sample_count: 2,
            double_count_guard_passed: true,
            records: [
              {
                pair_id: 'pair_fixture_01',
                symbol: 'BTCUSDT',
                episode_id: 'fixture-0',
                observed_net_pnl_usdt: '14.20',
                shadow_net_pnl_usdt: '11.40',
                execution_lift_usdt: '2.80',
                observed_minus_shadow_bps: '2.84',
              },
            ],
          },
          manual_journal_tweaks: { status: 'UNAVAILABLE', count: 0, records: [] },
          ai_advice: { status: 'UNAVAILABLE', count: 0, records: [] },
          exchange_history: { status: 'UNAVAILABLE', trade_count: 0, realized_pnl_by_asset: {}, fees_by_asset: {}, funding_by_asset: {}, trades: [] },
        },
        linked_episodes: [
          { episode_id: 'fixture-0', prospective_baseline_ids: ['fixture-base-1'], shadow_v2_observation_ids: [], manual_journal_trade_ids: [], ai_run_ids: [], reconciled_trade_ids: [] },
          { episode_id: 'fixture-shadow-v2-0', prospective_baseline_ids: [], shadow_v2_observation_ids: ['fixture-sh-1'], manual_journal_trade_ids: [], ai_run_ids: [], reconciled_trade_ids: [] },
        ],
      });
    }
    if (path.startsWith('/v1/ai/memory')) {
      return e({ memories: [] });
    }
    if (path.startsWith('/v1/opportunities/')) {
      return e({
        opportunity:
          opportunities.find((x) => x.episode_id === decodeURIComponent(path.split('/').pop()!)) || null,
      });
    }
    if (path.startsWith('/v1/bars?')) {
      const q = new URLSearchParams(path.split('?')[1]);
      const symbol = q.get('symbol');
      const frame = q.get('frame');
      const i = markets.findIndex((x) => x[0] === symbol);
      const f = frames.indexOf(frame as (typeof frames)[number]);
      if (i < 0 || f < 0) return unavailable();
      const base = Number(markets[i][1]);
      const span = [300000, 900000, 3600000, 14400000, 86400000][f];
      const end = Math.floor(now / span) * span;
      const bars = Array.from({ length: 80 }, (_, j) => {
        const p = base * (0.97 + j * 0.00038 + Math.sin(j * 0.66 + f) * 0.003);
        const o = p * (1 + Math.sin(j) * 0.001);
        return {
          open_ms: end - (80 - j) * span,
          end_ms: end - (79 - j) * span,
          open: o.toFixed(2),
          high: (Math.max(p, o) * 1.0015).toFixed(2),
          low: (Math.min(p, o) * 0.9985).toFixed(2),
          close: p.toFixed(2),
          volume: (100 + j * 3).toString(),
        };
      });
      return e({ symbol, frame, cutoff_ms: end, bars });
    }
    return unavailable();
  }

  async preview(input: PreviewInput) {
    const match = recorded.find((r) => key(r.input) === key(input));
    if (match) {
      return envelope({
        ...match.output,
        provenance: {
          stores: ['FIXTURE', 'quant_core.trade_planner', 'quant_core.portfolio_risk'],
          api_pin: 'b241a223615f505c148289a830651535d2423129',
        },
      });
    }
    return e(
      {
        valid: false,
        legs: [],
        estimated_fee: null,
        estimated_net_rr: null,
        exit_policy_summary:
          input.exit_policy?.summary ||
          (input.tp_targets.length === 0 ? 'DYNAMIC_EXIT_STOP_PROTECTED (NO_FIXED_TP)' : 'FIXED_TP_SL'),
        plan_sha256: null,
        rejection_reasons: ['FIXTURE_PREVIEW_NOT_CALCULATED'],
        trade_mode: 'DISABLED',
      },
      'UNAVAILABLE'
    );
  }

  async ackReceipt(input: NotificationReceiptInput): Promise<Snapshot> {
    const k = `${input.dedupe_key}:${input.revision}`;
    const cur = this.receiptStates.get(k) || ['ATTEMPTED', 'PROVIDER_ACK'];
    // S1-04: Direct HUMAN_ACTION is permitted after ATTEMPTED|PROVIDER_ACK|DEVICE_RECEIPT
    // without ever fabricating DEVICE_RECEIPT.
    if (input.state === 'DEVICE_RECEIPT' && !cur.includes('PROVIDER_ACK')) {
      return unavailable('UNAVAILABLE', 'RECEIPT_ORDER');
    }
    if (!cur.includes(input.state)) cur.push(input.state);
    this.receiptStates.set(k, cur);
    return e({ dedupe_key: input.dedupe_key, revision: input.revision, state: input.state, receipts: [...cur] });
  }

  async submitCommand(input: CommandInput): Promise<Snapshot> {
    const guard = verifyExplicitConfirmation({ commandType: input.command_type, targetMode: input.target_mode,
      summary: input.command_type, explicitlyConfirmed: input.confirm === true });
    if (!guard.confirmed) return unavailable('UNAVAILABLE', guard.reason);
    if (input.command_type === 'STRATEGY_SET_MODE' || input.command_type === 'STRATEGY_SET_ALLOCATIONS') {
      const isShadowToggle = input.command_type === 'STRATEGY_SET_MODE' &&
        (input.target_mode === 'SHADOW' || input.target_mode === 'INACTIVE');
      if ((!isShadowToggle && this.tradeMode !== 'SIMULATION') || !input.idempotency_key) return unavailable('UNAVAILABLE', 'COMMAND_BLOCKED');
      if (input.command_type === 'STRATEGY_SET_MODE') {
        const id = input.strategy_id;
        const mode = input.target_mode;
        if (!id || !qualified(id) || !mode) return unavailable('UNAVAILABLE', 'STRATEGY_NOT_QUALIFIED');
        if (mode === 'FLATTEN_AND_PAUSE') {
          return e({ command_status: 'PENDING', result: { accepted: true, status: 'QUEUED_FOR_WORKER' } });
        }
        if (mode === 'ACTIVE' && !/[1-9]/.test(this.allocations[id] ?? '')) return unavailable('UNAVAILABLE', 'ALLOCATION_REQUIRED');
        this.modes[id] = mode;
        if (mode === 'INACTIVE' || mode === 'SHADOW') delete this.allocations[id];
      } else {
        const map = input.allocations;
        if (!map || typeof map !== 'object' || Array.isArray(map) || Object.keys(map).some(id => !qualified(id))
          || !withinBudget(allocationTotal(Object.values(map)))) return unavailable('UNAVAILABLE', 'INVALID_ALLOCATIONS');
        this.allocations = { ...map };
        this.reloadRequired = true;
        for (const {strategy_id: id} of strategies.filter(s => qualified(s.strategy_id))) {
          if (/[1-9]/.test(map[id] ?? '')) this.modes[id] = 'ACTIVE';
          else if (this.modes[id] === 'ACTIVE') this.modes[id] = 'INACTIVE';
        }
      }
    }
    if (input.command_type === 'ARM_KILL_SWITCH') {
      this.killSwitchArmed = true;
      this.accountState = 'HALTED';
    } else if (input.command_type === 'DISARM_KILL_SWITCH') {
      this.killSwitchArmed = false;
      this.accountState = 'READY';
    }
    return e({
      command_id: 'fixture-cmd-1',
      idempotency_key: input.idempotency_key,
      command_type: input.command_type,
      command_status: 'PROCESSED',
      result: { accepted: true, status: input.command_type, account_state: this.accountState },
      trade_mode: 'SIMULATION',
    });
  }

  async runAi(input: AiRunInput, onEvent?: (ev: AiStreamEvent) => void): Promise<Snapshot> {
    const text = `[FIXTURE_ADVISORY] 仅示例研判 (${input.symbol || 'ALL'}): 当前机会包含 3 条 B2 ELIGIBLE 与 1 条 Shadow V2 动态出场观察。TRADE_MODE=DISABLED，不提交任何订单，不将 WATCH 提升为 EXECUTABLE。`;
    onEvent?.({ event: 'run_started', data: { run_id: 'fixture-ai-1', trade_mode: 'DISABLED' } });
    onEvent?.({ event: 'tool_result', data: { tool: 'get_opportunities', freshness_status: 'AVAILABLE' } });
    onEvent?.({ event: 'token', data: { delta: text } });
    const done = e({
      run_id: 'fixture-ai-1',
      run_status: 'FALLBACK_COMPLETED',
      provider: 'fixture_offline',
      model: 'deterministic-fixture-v1',
      advisory_text: text,
      draft_plan: null,
      tool_rounds: 0,
      tool_calls: 0,
      tool_trace: [
        { tool: 'get_market_context', status: 'AVAILABLE' },
        { tool: 'get_opportunities', status: 'AVAILABLE' },
        { tool: 'get_scorecard', status: 'AVAILABLE' },
      ],
      token_usage: { source: 'unknown', prompt_tokens: null, completion_tokens: null, total_tokens: null },
      fallback_used: true,
      fallback_reason: 'FIXTURE_MODE',
      advisory_only: true,
      trade_mode: 'DISABLED',
    });
    onEvent?.({ event: 'run_completed', data: done });
    return done;
  }
}
