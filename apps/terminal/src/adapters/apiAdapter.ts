import { decimal, episodeId, freshness, list, obj, safeSymbol, text, unavailable, visible,
  type Qualification, type StrategyMode, type Snapshot, type Wire } from '../contracts';
import type { AccountSummary, PositionRecord, OrderRecord, FillRecord, PriceBar,
  MarketSymbolData, OpportunityRecord, OpsSnapshot } from '../types/terminal';

export const endpoints = ['health','market','opportunities','risk','execution','incidents','ops','notifications','attribution'] as const;
export type Snapshots = Partial<Record<typeof endpoints[number] | 'bars', Snapshot>>;

// Use projections of the design records. Missing history, timestamps and metrics stay absent.
function usable(s?: Snapshot): Wire {
  return s && visible(s) ? s : {};
}
function part(row: Wire): Wire {
  return row.freshness_status === undefined || ['AVAILABLE','STALE'].includes(String(row.freshness_status)) ? row : {};
}
function direction<T extends string>(value: unknown, a: T, b: T) {
  return value === a ? a : value === b ? b : undefined;
}
export function ratioToPct(value: unknown): string {
  const d = decimal(value);
  if (d === '—') return '—';
  const neg = d.startsWith('-');
  const unsigned = neg ? d.slice(1) : d;
  const [whole, frac = ''] = unsigned.split('.');
  const shifted = whole + frac.padEnd(2, '0').slice(0, 2);
  const rem = frac.slice(2).replace(/0+$/, '');
  const trimmedWhole = shifted.replace(/^0+(?=\d)/, '') || '0';
  const body = rem ? `${trimmedWhole}.${rem}` : trimmedWhole;
  return neg && body !== '0' ? `-${body}` : body;
}
function metricDecimal(value: unknown): string {
  const direct = decimal(value);
  if (direct !== '—') return direct;
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const m = obj(value);
    const usdt = decimal(m.return_diff_usdt);
    if (usdt !== '—') return usdt;
    return decimal(m.return_diff_bps);
  }
  return '—';
}
function signalParityDecimal(value: unknown): string {
  if (value === null || value === undefined) return '—';
  const direct = decimal(value);
  if (direct !== '—') return direct;
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const sp = obj(value);
    if (sp.parity_status === 'NO_OVERLAP') return '—';
    if (typeof sp.overlap_decisions === 'number' && sp.overlap_decisions === 0) return '—';
    const pct = decimal(sp.signal_parity_pct ?? sp.parity_pct);
    if (pct !== '—') return pct;
    return ratioToPct(sp.parity_ratio);
  }
  return '—';
}
function nonNegInt(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}
function optStr(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined;
}
function normalizeComparisonSource(comparisonSource: unknown, liveSource: unknown): string | undefined {
  const comp = optStr(comparisonSource);
  if (comp) return comp;
  const live = optStr(liveSource);
  if (live === 'EXECUTION_WORKER') return 'LIVE_EXECUTION';
  return live;
}
export function adaptBars(snapshot?: Snapshot): PriceBar[] {
  const data = usable(snapshot);
  const bars = new Map<number, PriceBar>();
  for (const row of list(data.bars)) {
    const { open_ms, end_ms } = row;
    if (typeof open_ms !== 'number' || !Number.isSafeInteger(open_ms) || open_ms < 0 ||
      typeof end_ms !== 'number' || !Number.isSafeInteger(end_ms) || end_ms <= open_ms ||
      typeof data.cutoff_ms !== 'number' || end_ms > data.cutoff_ms ||
      (row.finality !== undefined && row.finality !== 'COMPLETE')) continue;
    const [open, high, low, close, volume] = ['open','high','low','close','volume'].map(k => Number(decimal(row[k])));
    if (![open,high,low,close,volume].every(Number.isFinite) || high < Math.max(open,close) ||
      low > Math.min(open,close) || volume < 0) continue;
    const time = Math.floor(open_ms / 1000);
    bars.set(time, {time,open,high,low,close,volume});
  }
  return [...bars.values()].sort((a,b) => a.time-b.time);
}

function strategyProjection(ops: Wire, manifests: Wire[], portfolio: Wire | null) {
  const catalog = ops.strategy_catalog;
  const legacy = catalog == null;
  const rows: Wire[] = legacy ? [...manifests] : Array.isArray(catalog) ? list(catalog)
    : Object.entries(obj(catalog)).map(([id, value]) => ({ ...obj(value), strategy_id: id }));
  if (legacy && portfolio?.strategy_id && !rows.some(r => r.strategy_id === portfolio.strategy_id)) rows.push(portfolio);
  const states = Array.isArray(ops.strategy_states)
    ? Object.fromEntries(list(ops.strategy_states).map(row => [text(row.strategy_id), row]))
    : obj(ops.strategy_states);
  const allocations = obj(ops.active_allocations);
  const seen = new Set<string>();
  const strategies = rows.flatMap(row => {
    const id = episodeId(row.strategy_id);
    if (!id || Object.hasOwn(Object.prototype,id) || seen.has(id)) return [];
    seen.add(id);
    const state = states[id];
    const detail = obj(state);
    const weight = decimal(allocations[id] ?? detail.allocation ?? row.allocation ?? '0.00');
    const qualification: Qualification = row.qualification === 'HOLD' || row.qualification === 'RETIRED'
      ? row.qualification : !legacy && row.qualification === 'QUALIFIED' ? 'QUALIFIED' : 'CANDIDATE';
    const rawMode = typeof state === 'string' ? state : detail.mode ?? row.mode;
    const mode: StrategyMode = rawMode === 'ACTIVE' || rawMode === 'SHADOW' || rawMode === 'PAUSE_NEW_ENTRIES'
      || rawMode === 'INACTIVE' ? rawMode
      : /[1-9]/.test(weight) || (legacy && id === portfolio?.strategy_id) ? 'ACTIVE'
      : row.observation_mode === 'SHADOW_OBSERVATION' ? 'SHADOW' : 'INACTIVE';
    const dev = obj(row.dev_benchmark ?? row.dev);
    const forward = obj(detail.forward_attribution ?? row.forward_attribution);
    const rawShadow = obj(forward.shadow).net_return_pct ?? forward.shadow_return_pct ?? row.shadow;
    const rawLive = obj(forward.live).net_return_pct ?? forward.live_return_pct ?? row.live;
    return [{
      strategy_id: id, strategy_version: text(row.strategy_version), qualification, mode,
      allocation: legacy && mode === 'ACTIVE' && allocations[id] == null ? '—' : weight,
      dev: {
        net: decimal(dev.net_return_pct ?? dev.net),
        sharpe: decimal(dev.sharpe),
        drawdown: decimal(dev.peak_dd_pct ?? dev.drawdown),
      },
      shadow: decimal(rawShadow),
      live: decimal(rawLive),
    }];
  });
  const baseValid = !legacy && ops.freshness_status === 'AVAILABLE' &&
    strategies.length === rows.length && Object.keys(allocations).every(id => seen.has(id));
  const strategy_writable = baseValid && ops.strategy_writable !== false;
  const shadow_writable = baseValid && (ops.shadow_writable === true || ops.shadow_writable === undefined);
  const reload_required = ops.reload_required === true;
  return {
    strategy_catalog: strategies, active_allocations: allocations, strategy_states: states,
    strategy_writable, shadow_writable, reload_required,
  };
}

export function adaptApi(input: Snapshots) {
  const risk = usable(input.risk), execution = usable(input.execution), worker = obj(execution.worker_state);
  const a = obj(risk.account);
  const account = {
    freshness_status: input.risk?.freshness_status ?? 'UNAVAILABLE',
    total_equity_usdt: decimal(a.total_equity_usdt), available_margin_usdt: decimal(a.available_margin_usdt),
    gross_exposure_usdt: decimal(a.gross_exposure_usdt), effective_leverage: decimal(a.effective_leverage),
    today_realized_pnl_usdt: decimal(a.today_realized_pnl_usdt),
  } satisfies Partial<AccountSummary>;
  const positions = list(risk.positions).map(p => ({
    symbol: text(p.symbol), side: direction(p.side,'LONG','SHORT'), qty: decimal(p.position_qty ?? p.qty),
    off_universe: p.off_universe === true || !safeSymbol(p.symbol), entry_price: decimal(p.entry_price),
    mark_price: decimal(p.mark_price), notional_usdt: decimal(p.notional_usdt),
    unrealized_pnl_usdt: decimal(p.unrealized_pnl_usdt), liquidation_price: decimal(p.liquidation_price),
    sl_price: decimal(p.stop_price ?? p.sl_price ?? list(p.protective_orders)[0]?.stop_price),
    protection_status: p.protection_status === 'EXCHANGE_PROTECTED' || p.protection_status === 'UNPROTECTED'
      ? p.protection_status : ['PARTIAL_PROTECTION','PARTIAL_PROTECTED'].includes(String(p.protection_status))
        ? 'PARTIAL_PROTECTED' : 'UNKNOWN',
  } satisfies Partial<PositionRecord>));
  const orders = list(worker.open_orders ?? execution.open_orders ?? execution.orders ?? risk.open_orders).map(o => ({
    order_id: text(o.order_id ?? o.client_order_id), symbol: text(o.symbol), side: direction(o.side,'BUY','SELL'),
    qty: decimal(o.original_qty ?? o.qty ?? o.quantity), filled_qty: decimal(o.filled_qty),
    price: decimal(o.order_px ?? o.price ?? o.stop_px), state: text(o.state ?? o.status),
  } satisfies Partial<OrderRecord> & {state:string}));
  const symbolByPair = new Map<string, string>();
  for (const r of list(obj(execution.execution_lift).records)) {
    if (typeof r.pair_id === 'string' && typeof r.symbol === 'string') symbolByPair.set(r.pair_id, r.symbol);
  }
  const symbolByOrder = new Map<string, string>();
  for (const o of list(worker.open_orders ?? execution.open_orders ?? execution.orders ?? risk.open_orders)) {
    if (typeof o.symbol !== 'string') continue;
    if (typeof o.client_order_id === 'string') symbolByOrder.set(o.client_order_id, o.symbol);
    if (typeof o.order_id === 'string') symbolByOrder.set(o.order_id, o.symbol);
    if (typeof o.intent_id === 'string') symbolByOrder.set(o.intent_id, o.symbol);
  }
  const fills = list(execution.fills).map(f => {
    const resolvedSymbol = f.symbol
      ?? (typeof f.pair_id === 'string' ? symbolByPair.get(f.pair_id) : undefined)
      ?? (typeof f.client_order_id === 'string' ? symbolByOrder.get(f.client_order_id) : undefined)
      ?? (typeof f.intent_id === 'string' ? symbolByOrder.get(f.intent_id) : undefined);
    const resolvedSide = direction(f.side,'BUY','SELL')
      ?? (f.aggressor_side === 1 ? 'BUY' : f.aggressor_side === -1 ? 'SELL' : undefined);
    return {
      fill_id: text(f.fill_id), order_id: text(f.order_id ?? f.client_order_id), symbol: text(resolvedSymbol),
      side: resolvedSide, qty: decimal(f.qty ?? f.quantity ?? f.fill_qty),
      price: decimal(f.price ?? f.fill_price ?? f.fill_px), fee_usdt: decimal(f.fee_usdt),
      realized_pnl_usdt: decimal(f.realized_pnl_usdt),
    } satisfies Partial<FillRecord>;
  });
  const market = list(usable(input.market).symbols).flatMap(row => {
    if (!safeSymbol(row.symbol)) return [];
    const source = part(row);
    const mark = part(obj(source.mark)), quote = part(obj(source.quote)), oi = part(obj(source.open_interest));
    const funding = part(obj(source.funding));
    const status = freshness(row.freshness_status ?? input.market?.freshness_status);
    const markStatus = freshness(obj(source.mark).freshness_status ?? status);
    return [{
      symbol: row.symbol, mark_price: decimal(mark.markPrice ?? source.mark_price),
      funding_rate: decimal(mark.lastFundingRate ?? funding.last_settled_rate ?? source.funding_rate),
      open_interest: decimal(oi.openInterest ?? source.open_interest),
      spread_bps: decimal(quote.spread_bps ?? source.spread_bps), change_24h_pct: decimal(source.change_24h_pct),
      freshness_status: status === 'AVAILABLE' ? markStatus : status,
    } satisfies Partial<MarketSymbolData>];
  });
  const opportunities = list(usable(input.opportunities).opportunities).flatMap(o => {
    const id = episodeId(o.episode_id);
    if (!id || !safeSymbol(o.symbol) || !Object.keys(part(o)).length) return [];
    const g = obj(o.geometry);
    const status = o.market_status === 'EXECUTABLE' ? 'ELIGIBLE' : o.market_status;
    const exitPolicy = obj(o.exit_policy);
    const record = {
      episode_id: id, symbol: o.symbol, revision: typeof o.revision === 'number' ? o.revision : undefined,
      direction: direction(o.direction,'LONG','SHORT'), family: text(o.family), strategy_id: text(o.strategy_id),
      market_status: status === 'NO_SETUP' ? status : direction(status,'ELIGIBLE','WATCH'),
      expiry_ms: typeof o.expiry_ms === 'number' ? o.expiry_ms : undefined,
      freshness_status: input.opportunities?.freshness_status === 'STALE' || o.expired === true ? 'STALE'
        : freshness(o.freshness_status ?? input.opportunities?.freshness_status),
      entry_low: decimal(g.entry_low ?? g.entry_price ?? g.entry ?? g.entry_reference),
      entry_high: decimal(g.entry_high), hard_stop: decimal(g.hard_stop), net_rr: decimal(g.net_rr ?? o.net_rr),
      targets: list(g.targets).map((t,i) => ({label: '目标' + (i+1),price:decimal(t.price),fraction:decimal(t.fraction),net_r:decimal(t.net_r)})),
    } satisfies Partial<OpportunityRecord>;
    return [{...record, shadow: o.observation_mode === 'SHADOW_OBSERVATION', rules: obj(o.rules),
      entry: decimal(g.entry_price ?? g.entry ?? g.entry_reference ?? g.entry_low), hint: obj(o.execution_hint),
      policy: exitPolicy.policy_kind ?? obj(exitPolicy[o.symbol]).policy_kind}];
  });
  const ops = usable(input.ops);
  const heartbeat = (v: unknown) => {
    const h = obj(v);
    return {status:freshness(h.freshness_status),tick_state:text(h.tick_state),
      ...(typeof h.cycles === 'number' && {cycles:h.cycles}),
      ...(typeof h.as_of_ms === 'number' && {last_ms:h.as_of_ms})} satisfies Partial<OpsSnapshot['radar']>;
  };
  const rawBurnin = ops.pilot_burnin;
  const pb = rawBurnin && typeof rawBurnin === 'object' && !Array.isArray(rawBurnin) ? obj(rawBurnin) : null;
  const intField = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) ? v : undefined;
  const pilot_burnin = pb ? {
    status: text(pb.status),
    updated_ms: intField(pb.updated_ms),
    last_slot_ms: intField(pb.last_slot_ms),
    latest_venue_slot_ms: intField(pb.latest_venue_slot_ms),
    cursor_lag_slots: intField(pb.cursor_lag_slots),
    venue_clock_offset_ms: intField(pb.venue_clock_offset_ms),
    venue_bracket_width_ms: intField(pb.venue_bracket_width_ms),
    consecutive_errors: intField(pb.consecutive_errors),
    degraded_reason: typeof pb.degraded_reason === 'string' ? pb.degraded_reason : undefined,
    last_slot_mode: typeof pb.last_slot_mode === 'string' ? pb.last_slot_mode : undefined,
    live_slot_count: intField(pb.live_slot_count),
    backfill_slot_count: intField(pb.backfill_slot_count),
    pending_notifications: intField(pb.pending_notifications),
  } : null;
  const rawRegManifests = list(ops.registered_manifests ?? ops.strategy_manifests);
  const registered_manifests = rawRegManifests.map(m => ({
    strategy_id: text(m.strategy_id),
    strategy_version: text(m.strategy_version),
    spec_sha256: typeof m.spec_sha256 === 'string' ? m.spec_sha256 : undefined,
    observation_mode: typeof m.observation_mode === 'string' ? m.observation_mode : undefined,
    abi_version: typeof m.abi_version === 'string' ? m.abi_version : undefined,
  }));
  const fallbackV4Manifest = rawRegManifests.find(m => m.abi_version === 'V4.0' && m.observation_mode === 'SIMULATION')
    ?? rawRegManifests.find(m => m.abi_version === 'V4.0')
    ?? null;
  const rawManifest = execution.portfolio_manifest ?? execution.candidate_manifest ?? ops.portfolio_manifest ?? risk.portfolio_manifest ?? fallbackV4Manifest;
  const pm = rawManifest && typeof rawManifest === 'object' && !Array.isArray(rawManifest) ? obj(rawManifest) : null;
  const rawSymbolWeights = pm ? obj(pm.symbol_weights ?? pm.target_weights ?? pm.realized_weights) : {};
  const hasTrueSleeveWeights = Boolean(pm && pm.sleeve_weights && typeof pm.sleeve_weights === 'object' && !Array.isArray(pm.sleeve_weights));
  const rawSleeveWeights = hasTrueSleeveWeights ? obj(pm!.sleeve_weights) : null;
  const pmExecProf = pm ? obj(pm.execution_profile) : {};
  const pmFilterMeta = pm ? obj(pm.filter_meta) : {};
  const pmCatStop = pm ? obj(pm.catastrophe_stop) : {};
  const maxGrossRaw = pm ? decimal(pm.max_gross_leverage ?? pmExecProf.max_gross_leverage ?? pmFilterMeta.max_gross_leverage) : '—';
  const portfolio_v2 = pm ? {
    strategy_id: typeof pm.strategy_id === 'string' && pm.strategy_id.trim() ? pm.strategy_id.trim() : undefined,
    strategy_version: typeof pm.strategy_version === 'string' && pm.strategy_version.trim() ? pm.strategy_version.trim() : undefined,
    symbol_weights: {
      BTCUSDT: decimal(rawSymbolWeights.BTCUSDT ?? rawSymbolWeights.BTC),
      ETHUSDT: decimal(rawSymbolWeights.ETHUSDT ?? rawSymbolWeights.ETH),
      SOLUSDT: decimal(rawSymbolWeights.SOLUSDT ?? rawSymbolWeights.SOL),
    },
    sleeve_weights: rawSleeveWeights
      ? Object.fromEntries(Object.entries(rawSleeveWeights).map(([k, v]) => [k, decimal(v)]))
      : null,
    gross_leverage: decimal(pm.gross_leverage ?? a.effective_leverage),
    max_gross_leverage: maxGrossRaw === '—' ? '1.85' : maxGrossRaw,
    catastrophe_stop_status: typeof pm.catastrophe_stop_status === 'string'
      ? pm.catastrophe_stop_status
      : typeof pm.algo_sl_status === 'string'
        ? pm.algo_sl_status
        : Object.keys(pmCatStop).length > 0
          ? 'CONFIGURED_FLAT'
          : undefined,
  } : null;

  const attrSnapshot = usable(input.attribution);
  const attrComponents = obj(attrSnapshot.components);
  const rawLvs = attrSnapshot.live_vs_shadow ?? attrComponents.live_vs_shadow;
  const lvsDirect = rawLvs && typeof rawLvs === 'object' && !Array.isArray(rawLvs) ? obj(rawLvs) : null;
  const rawFourWay = attrSnapshot.daily_portfolio_attribution ?? attrComponents.portfolio_four_way_attribution;
  const fourWay = rawFourWay && typeof rawFourWay === 'object' && !Array.isArray(rawFourWay) ? obj(rawFourWay) : null;
  let live_vs_shadow: {
    as_of_date: string | undefined;
    live_source: string | undefined;
    comparison_source: string | undefined;
    live_tier_usdt: string | undefined;
    reference_tier_usdt: string | undefined;
    live_equity_usdt: string;
    shadow_equity_usdt: string;
    signal_parity: string;
    signal_parity_pct: string | null;
    parity_status: string | undefined;
    overlap_decisions: number | undefined;
    total_decisions: number | undefined;
    min_notional_lot_gap: string;
    slippage_and_fee_diff: string;
    funding_and_restart_diff: string;
    funding_bps: string;
    restart_bps: string;
    unattributed_bps: string;
    unattributed_usdt: string;
    status: string | undefined;
  } | null = null;
  if (lvsDirect && lvsDirect.status !== 'UNAVAILABLE') {
    const overlap = nonNegInt(lvsDirect.overlap_decisions);
    const total = nonNegInt(lvsDirect.total_decisions);
    const parityRaw = lvsDirect.parity_status === 'NO_OVERLAP' || overlap === 0
      ? '—'
      : signalParityDecimal(lvsDirect.signal_parity_pct ?? lvsDirect.signal_parity);
    const parityStatus = optStr(lvsDirect.parity_status) ?? (overlap === 0 ? 'NO_OVERLAP' : undefined);
    const liveSource = optStr(lvsDirect.live_source ?? fourWay?.live_source);
    const comparisonSource = normalizeComparisonSource(
      lvsDirect.comparison_source ?? fourWay?.comparison_source,
      liveSource,
    );
    live_vs_shadow = {
      as_of_date: optStr(lvsDirect.as_of_date),
      live_source: liveSource,
      comparison_source: comparisonSource,
      live_tier_usdt: optStr(lvsDirect.live_tier_usdt ?? fourWay?.live_tier_usdt),
      reference_tier_usdt: optStr(lvsDirect.reference_tier_usdt ?? fourWay?.primary_reference_tier_usdt),
      live_equity_usdt: decimal(lvsDirect.live_equity_usdt),
      shadow_equity_usdt: decimal(lvsDirect.shadow_equity_usdt),
      signal_parity: parityRaw,
      signal_parity_pct: parityRaw === '—' ? null : parityRaw,
      parity_status: parityStatus,
      overlap_decisions: overlap,
      total_decisions: total,
      min_notional_lot_gap: metricDecimal(lvsDirect.min_notional_lot_gap),
      slippage_and_fee_diff: metricDecimal(lvsDirect.slippage_and_fee_diff),
      funding_and_restart_diff: metricDecimal(lvsDirect.funding_and_restart_diff),
      funding_bps: decimal(lvsDirect.funding_bps),
      restart_bps: decimal(lvsDirect.restart_bps),
      unattributed_bps: decimal(lvsDirect.unattributed_bps),
      unattributed_usdt: decimal(lvsDirect.unattributed_usdt),
      status: optStr(lvsDirect.status) ?? optStr(lvsDirect.freshness_status),
    };
  } else if (fourWay && (fourWay.status === 'AVAILABLE' || list(fourWay.days).length > 0)) {
    const days = list(fourWay.days);
    const latestDay = days[0];
    const sp = obj(latestDay?.signal_parity);
    const tiers = obj(fourWay.shadow_tiers_summary);
    const liveTier = optStr(latestDay?.live_tier_usdt ?? fourWay.live_tier_usdt);
    const refTier = optStr(latestDay?.reference_tier_usdt ?? fourWay.primary_reference_tier_usdt);
    const overlap = nonNegInt(sp.overlap_decisions);
    const total = nonNegInt(sp.total_decisions);
    const parityRaw = sp.parity_status === 'NO_OVERLAP' || overlap === 0
      ? '—'
      : signalParityDecimal(latestDay?.signal_parity);
    const parityStatus = optStr(sp.parity_status) ?? (overlap === 0 ? 'NO_OVERLAP' : undefined);
    const liveSource = optStr(fourWay.live_source);
    const comparisonSource = normalizeComparisonSource(
      latestDay?.comparison_source ?? fourWay.comparison_source,
      liveSource,
    );
    const fr = obj(latestDay?.funding_and_restart_diff);
    live_vs_shadow = {
      as_of_date: optStr(latestDay?.utc_date),
      live_source: liveSource,
      comparison_source: comparisonSource,
      live_tier_usdt: liveTier,
      reference_tier_usdt: refTier,
      live_equity_usdt: decimal(latestDay?.live_equity_usdt ?? (liveTier ? obj(tiers[liveTier]).latest_equity_usdt : undefined)),
      shadow_equity_usdt: decimal(latestDay?.shadow_equity_usdt ?? (refTier ? obj(tiers[refTier]).latest_equity_usdt : undefined)),
      signal_parity: parityRaw,
      signal_parity_pct: parityRaw === '—' ? null : parityRaw,
      parity_status: parityStatus,
      overlap_decisions: overlap,
      total_decisions: total,
      min_notional_lot_gap: metricDecimal(latestDay?.min_notional_lot_gap),
      slippage_and_fee_diff: metricDecimal(latestDay?.slippage_and_fee_diff),
      funding_and_restart_diff: metricDecimal(latestDay?.funding_and_restart_diff),
      funding_bps: decimal(latestDay?.funding_bps ?? fr.funding_diff_bps),
      restart_bps: decimal(latestDay?.restart_bps ?? fr.restart_diff_bps),
      unattributed_bps: decimal(latestDay?.unattributed_bps),
      unattributed_usdt: decimal(latestDay?.unattributed_usdt),
      status: optStr(fourWay.status) ?? 'AVAILABLE',
    };
  }

  return {account,positions,orders,fills,market,opportunities,bars:adaptBars(input.bars),
    health: input.health ?? unavailable(), risk, execution,
    ops:{...strategyProjection(ops,rawRegManifests,pm),radar:heartbeat(ops.radar),guardian:heartbeat(ops.guardian),execution_worker:heartbeat(ops.execution_worker),pilot_burnin,registered_manifests},
    incidents:list(usable(input.incidents).incidents), notifications:list(usable(input.notifications).notifications),
    attribution:attrComponents,
    portfolio_v2,
    live_vs_shadow};
}
export type LiveData = ReturnType<typeof adaptApi>;
