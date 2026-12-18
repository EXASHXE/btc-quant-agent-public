import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App, TerminalSession } from '../src/App';
import { AiAttribution } from '../src/features/ai/AiAttribution';
import { Ops } from '../src/features/ops/Ops';
import { Account } from '../src/features/risk/Account';
import { TradeTicket } from '../src/features/trade/TradeTicket';
import { ApiClient } from '../src/platform/apiClient';
import { FixtureClient } from '../src/platform/fixture';
import { MemorySecureStorage } from '../src/platform/secureStorage';
import { unavailable, type Snapshot } from '../src/contracts';

vi.mock('../src/components/MarketChart', () => ({ MarketChart: () => <div aria-label="test chart" /> }));

afterEach(() => {
  cleanup();
  history.replaceState({}, '', '/');
  document.documentElement.dataset.theme = 'ouroboros';
});

const fixture = new FixtureClient();

describe('R4.2 theme switcher and scope-matched trade_mode banner', () => {
  it('switches between ouroboros and ancient-light (Daybreak) themes', async () => {
    render(<App />);
    expect(document.documentElement.dataset.theme).toBe('ouroboros');
    const toggle = screen.getByTestId('theme-switcher');
    fireEvent.click(toggle);
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('ancient-light'));
    fireEvent.click(toggle);
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('ouroboros'));
  });

  it('keeps session active on SIMULATION/LIVE_PILOT trade_mode with matching mode banner and zero submit buttons', async () => {
    const get = vi.fn(async (path: string): Promise<Snapshot> => {
      if (path === '/v1/health') {
        return {
          ...unavailable('AVAILABLE'),
          as_of_ms: 1797073200000,
          trade_mode: 'SIMULATION',
          build_pin: 'TEST',
          liveness: 'OK',
        };
      }
      return fixture.get(path);
    });
    render(
      <TerminalSession
        session={{
          client: { get, preview: fixture.preview.bind(fixture) },
          fixture: false,
          storage: new MemorySecureStorage(),
          id: 99,
        }}
        onSettings={vi.fn()}
      />
    );
    await waitFor(() =>
      expect(screen.getByTestId('trade-mode-banner').textContent).toContain('TRADE_MODE: SIMULATION')
    );
    // Session was NOT kicked out or cleared to REVOKED/UNAVAILABLE
    expect(screen.queryByText(/授权失效/)).toBeNull();
    expect(screen.queryByRole('button', { name: /submit|下单|提交订单/i })).toBeNull();
  });
});

describe('optional-TP dynamic exit and POST_ONLY_TTL preview ticket', () => {
  it('allows preview with empty tp_targets, POST_ONLY_TTL order type, and displays dynamic exit summary', async () => {
    const storage = new MemorySecureStorage();
    await storage.setToken('B'.repeat(43));
    const dynamicResp: Snapshot = {
      ...unavailable('AVAILABLE'),
      as_of_ms: 1000,
      valid: true,
      legs: [
        { role: 'ENTRY', order_type: 'LIMIT', time_in_force: 'GTX', quantity: '0.1', price: '98426.8' },
        { role: 'SL', order_type: 'STOP_MARKET', quantity: '0.1', stop_price: '96500', reduce_only: true, is_algo: true },
      ],
      estimated_fee: '1.968536',
      estimated_net_rr: null,
      exit_policy_summary: 'DYNAMIC_X3_STOP_PROTECTED',
      plan_sha256: 'e'.repeat(64),
      rejection_reasons: [],
      trade_mode: 'DISABLED',
    };
    const fetcher = vi.fn(async () => new Response(JSON.stringify(dynamicResp)));
    const client = new ApiClient('https://quant.test', storage, fetcher as unknown as typeof fetch);
    const shadowOpp = {
      episode_id: 'shadow-v2:BTCUSDT:1',
      revision: 2,
      symbol: 'BTCUSDT',
      direction: 'LONG',
      market_status: 'WATCH',
      observation_mode: 'SHADOW_OBSERVATION',
      strategy_id: 'MOCK_SHADOW_V2',
      freshness_status: 'AVAILABLE',
      expired: false,
      exit_policy: { policy_kind: 'DYNAMIC_X3', has_fixed_tp: false, hard_stop_required: true, summary: 'DYNAMIC_X3_STOP_PROTECTED' },
      execution_hint: { profile: 'POST_ONLY_TTL', ttl_ms: 45000, fallback_to_taker: true },
      geometry: { entry_price: '98426.80', hard_stop: '96500', targets: [] },
    };

    render(<TradeTicket client={client} opportunity={shadowOpp} risk={unavailable()} fixture />);
    await waitFor(() => expect(screen.getByText('DYNAMIC_X3_STOP_PROTECTED')).toBeTruthy());
    expect(fetcher).toHaveBeenCalledTimes(1);
    const [, init] = (fetcher.mock.calls as unknown as [string, RequestInit][])[0];
    const sent = JSON.parse(String(init.body));
    expect(sent.tp_targets).toEqual([]);
    expect(sent.order_type).toBe('POST_ONLY_TTL');
    expect(sent.strategy_id).toBe('MOCK_SHADOW_V2');
    expect(screen.getByText('动态出场 (N/A)')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /submit|下单|提交订单/i })).toBeNull();
  });
});

describe('4-state push receipt UI, AI streaming, attribution, and R4.2 calendar', () => {
  it('never fabricates DEVICE_RECEIPT in web UI and enables HUMAN_ACTION only after DEVICE_RECEIPT', async () => {
    const f = new FixtureClient();
    const notifs = await f.get('/v1/notifications');
    const ops = await f.get('/v1/ops');
    const health = await f.get('/v1/health');
    const onRefresh = vi.fn(async () => {});
    const { rerender } = render(
      <Ops
        health={health}
        ops={ops}
        incidents={unavailable()}
        pushPermission="granted"
        notifications={notifs}
        client={f}
        onRefresh={onRefresh}
      />
    );
    // Web UI MUST NOT expose a fake DEVICE_RECEIPT button
    expect(screen.queryByRole('button', { name: '记录设备回执' })).toBeNull();
    expect(screen.getByText('等待设备推送回执')).toBeTruthy();
    const humanBtn = screen.getByRole('button', { name: '人工确认' });
    expect((humanBtn as HTMLButtonElement).disabled).toBe(true);

    // Once external device channel records DEVICE_RECEIPT, HUMAN_ACTION becomes enabled
    const first = (notifs.notifications as { dedupe_key: string; revision: number }[])[0];
    await f.ackReceipt({
      dedupe_key: first.dedupe_key,
      revision: first.revision,
      state: 'DEVICE_RECEIPT',
      evidence_id: 'device-push-1',
    });
    const updated = await f.get('/v1/notifications');
    rerender(
      <Ops
        health={health}
        ops={ops}
        incidents={unavailable()}
        pushPermission="granted"
        notifications={updated}
        client={f}
        onRefresh={onRefresh}
      />
    );
    const humanBtn2 = screen.getByRole('button', { name: '人工确认' });
    expect((humanBtn2 as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(humanBtn2);
    await waitFor(() => expect(screen.getByText(/已记录人工确认/)).toBeTruthy());
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it('streams AI runs over SSE via ApiClient and displays separated attribution components', async () => {
    const storage = new MemorySecureStorage();
    await storage.setToken('C'.repeat(43));
    const sseBody = new ReadableStream({
      start(c) {
        const enc = new TextEncoder();
        c.enqueue(enc.encode('id: ai:1\nevent: run_started\ndata: {"run_id":"r-1"}\n\n'));
        c.enqueue(enc.encode('id: ai:2\nevent: tool_result\ndata: {"tool":"get_opportunities","freshness_status":"AVAILABLE"}\n\n'));
        c.enqueue(enc.encode('id: ai:3\nevent: token\ndata: {"delta":"BTCUSDT WATCH advisory"}\n\n'));
        c.enqueue(
          enc.encode(
            'id: ai:4\nevent: run_completed\ndata: ' +
              JSON.stringify({
                ...unavailable('AVAILABLE'),
                as_of_ms: 1000,
                run_id: 'r-1',
                status: 'COMPLETED',
                provider: 'mock',
                model: 'mock-1',
                advisory_text: 'BTCUSDT WATCH advisory',
                tool_rounds: 1,
                tool_calls: 1,
                token_usage: { source: 'provider', total_tokens: 180 },
                fallback_used: false,
              }) +
              '\n\n'
          )
        );
        c.close();
      },
    });
    const fetcher = vi.fn(
      async () => new Response(sseBody, { headers: { 'Content-Type': 'text/event-stream' } })
    );
    const client = new ApiClient('https://quant.test', storage, fetcher as unknown as typeof fetch);
    const attr = await fixture.get('/v1/attribution');

    render(<AiAttribution client={client} attribution={attr} episode="fixture-0" fixture={false} />);
    expect(screen.getByText('DEFERRED_INFRA2')).toBeTruthy();
    expect(screen.getByText('fixture-shadow-v2-0')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /发起 AI 研判/ }));
    await waitFor(() => expect(screen.getByTestId('ai-advisory-output').textContent).toContain('BTCUSDT WATCH advisory'));
    expect(screen.getByText('180')).toBeTruthy();
    expect(screen.getByText('provider')).toBeTruthy();
  });

  it('renders interactive R4.2 realized calendar in fixture mode and UNAVAILABLE in live mode', async () => {
    const risk = await fixture.get('/v1/risk');
    const { rerender } = render(<Account risk={risk} incidents={unavailable()} fixture={true} hide={false} />);
    fireEvent.click(screen.getByRole('tab', { name: '每日已实现日历' }));
    expect(screen.getByTestId('realized-calendar')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /42\.10/ }));
    expect(screen.getByText(/UTC 12-02/)).toBeTruthy();

    rerender(<Account risk={risk} incidents={unavailable()} fixture={false} hide={false} />);
    expect(screen.getByText(/历史成交、费用及每日已实现收益流水未接入/)).toBeTruthy();
  });
});
