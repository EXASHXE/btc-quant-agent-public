import { decimal, episodeId, freshness, list, obj, safeSymbol, text, unavailable, visible,
  type Snapshot, type Wire } from '../contracts';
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
  const fills = list(execution.fills).map(f => ({
    fill_id: text(f.fill_id), order_id: text(f.order_id ?? f.client_order_id), symbol: text(f.symbol),
    side: direction(f.side,'BUY','SELL'), qty: decimal(f.qty ?? f.quantity ?? f.fill_qty),
    price: decimal(f.price ?? f.fill_price), fee_usdt: decimal(f.fee_usdt),
    realized_pnl_usdt: decimal(f.realized_pnl_usdt),
  } satisfies Partial<FillRecord>));
  const market = list(usable(input.market).symbols).flatMap(row => {
    if (!safeSymbol(row.symbol)) return [];
    const source = part(row);
    const mark = part(obj(source.mark)), quote = part(obj(source.quote)), oi = part(obj(source.open_interest));
    const status = freshness(row.freshness_status ?? input.market?.freshness_status);
    const markStatus = freshness(obj(source.mark).freshness_status ?? status);
    return [{
      symbol: row.symbol, mark_price: decimal(mark.markPrice ?? source.mark_price),
      funding_rate: decimal(mark.lastFundingRate ?? source.funding_rate), open_interest: decimal(oi.openInterest ?? source.open_interest),
      spread_bps: decimal(quote.spread_bps ?? source.spread_bps), change_24h_pct: decimal(source.change_24h_pct),
      freshness_status: status === 'AVAILABLE' ? markStatus : status,
    } satisfies Partial<MarketSymbolData>];
  });
  const opportunities = list(usable(input.opportunities).opportunities).flatMap(o => {
    const id = episodeId(o.episode_id);
    if (!id || !safeSymbol(o.symbol) || !Object.keys(part(o)).length) return [];
    const g = obj(o.geometry);
    const status = o.market_status === 'EXECUTABLE' ? 'ELIGIBLE' : o.market_status;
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
      entry: decimal(g.entry_price ?? g.entry ?? g.entry_reference ?? g.entry_low), hint: obj(o.execution_hint), policy: obj(o.exit_policy).policy_kind}];
  });
  const ops = usable(input.ops);
  const heartbeat = (v: unknown) => {
    const h = obj(v);
    return {status:freshness(h.freshness_status),tick_state:text(h.tick_state),
      ...(typeof h.cycles === 'number' && {cycles:h.cycles}),
      ...(typeof h.as_of_ms === 'number' && {last_ms:h.as_of_ms})} satisfies Partial<OpsSnapshot['radar']>;
  };
  return {account,positions,orders,fills,market,opportunities,bars:adaptBars(input.bars),
    health: input.health ?? unavailable(), risk, execution, ops:{radar:heartbeat(ops.radar),guardian:heartbeat(ops.guardian)},
    incidents:list(usable(input.incidents).incidents), notifications:list(usable(input.notifications).notifications),
    attribution:obj(usable(input.attribution).components)};
}
export type LiveData = ReturnType<typeof adaptApi>;
