import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { adaptApi } from '../src/adapters/apiAdapter';
import type { Snapshot } from '../src/contracts';
import {
  LiveVsShadowAttributionCard,
  PortfolioManifestCard,
} from '../src/r42/PortfolioAttributionPanel';

afterEach(() => {
  cleanup();
});

const baseEnvelope = {
  schema_version: 'INFRA20_V1' as const,
  as_of_ms: 1777335000000,
  freshness_status: 'AVAILABLE' as const,
  provenance: { stores: ['trade_execution'] },
};

describe('V4 multi-sleeve portfolio & Live $500 vs Shadow $5,000 attribution panel', () => {
  it('adapts and renders active CandidateManifestV2 weights, leverage meter, Algo-SL status, and 4-way attribution', () => {
    const execution: Snapshot = {
      ...baseEnvelope,
      portfolio_manifest: {
        strategy_id: 'P',
        strategy_version: '2.1.0',
        sleeve_weights: {
          BTCUSDT: '0.45',
          ETHUSDT: '0.35',
          SOLUSDT: '0.20',
        },
        gross_leverage: '1.42',
        max_gross_leverage: '1.85',
        catastrophe_stop_status: 'EXCHANGE_PROTECTED',
      },
    };
    const attribution: Snapshot = {
      ...baseEnvelope,
      live_vs_shadow: {
        as_of_date: '2026-12-24',
        live_equity_usdt: '504.25',
        shadow_equity_usdt: '5041.80',
        signal_parity: '100.0',
        min_notional_lot_gap: '-0.85',
        slippage_and_fee_diff: '-0.32',
        funding_and_restart_diff: '0.04',
        status: 'AVAILABLE',
      },
    };

    const adapted = adaptApi({ execution, attribution });
    expect(adapted.portfolio_v2).toEqual({
      strategy_id: 'P',
      strategy_version: '2.1.0',
      sleeve_weights: { BTCUSDT: '0.45', ETHUSDT: '0.35', SOLUSDT: '0.20' },
      gross_leverage: '1.42',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'EXCHANGE_PROTECTED',
    });
    expect(adapted.live_vs_shadow).toEqual({
      as_of_date: '2026-12-24',
      live_equity_usdt: '504.25',
      shadow_equity_usdt: '5041.80',
      signal_parity: '100.0',
      min_notional_lot_gap: '-0.85',
      slippage_and_fee_diff: '-0.32',
      funding_and_restart_diff: '0.04',
      status: 'AVAILABLE',
    });

    render(
      <>
        <PortfolioManifestCard portfolio={adapted.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adapted.live_vs_shadow} hide={false} />
      </>
    );

    expect(screen.getByTestId('v4-sleeve-btc').textContent).toContain('45.0%');
    expect(screen.getByTestId('v4-sleeve-eth').textContent).toContain('35.0%');
    expect(screen.getByTestId('v4-sleeve-sol').textContent).toContain('20.0%');
    expect(screen.getByTestId('v4-leverage-meter').textContent).toContain('1.42x / 1.85x');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('已保护');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).toContain('2026-12-24');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('100.0%');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('-0.85 USDT');
    expect(screen.getByTestId('v4-attr-slip-fee').textContent).toContain('-0.32 USDT');
    expect(screen.getByTestId('v4-attr-fund-restart').textContent).toContain('0.04 USDT');
  });

  it('gracefully handles absent optional fields and masks values when hide=true', () => {
    const adapted = adaptApi({});
    expect(adapted.portfolio_v2).toBeNull();
    expect(adapted.live_vs_shadow).toBeNull();

    const { rerender } = render(
      <>
        <PortfolioManifestCard portfolio={adapted.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adapted.live_vs_shadow} hide={false} />
      </>
    );

    expect(screen.getByTestId('v4-portfolio-panel').textContent).toContain('暂无数据');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('待核验');
    expect(screen.getByTestId('v4-live-shadow-panel').textContent).toContain('按日待同步');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('暂无数据');

    rerender(
      <>
        <PortfolioManifestCard
          portfolio={{
            strategy_id: 'P',
            strategy_version: '2.1.0',
            sleeve_weights: { BTCUSDT: '0.5', ETHUSDT: '0.3', SOLUSDT: '0.2' },
            gross_leverage: '2.10',
            max_gross_leverage: '1.85',
            catastrophe_stop_status: 'UNPROTECTED',
          }}
          hide={true}
        />
        <LiveVsShadowAttributionCard
          attribution={{
            as_of_date: '2026-12-24',
            live_equity_usdt: '500',
            shadow_equity_usdt: '5000',
            signal_parity: '100',
            min_notional_lot_gap: '0',
            slippage_and_fee_diff: '0',
            funding_and_restart_diff: '0',
            status: 'AVAILABLE',
          }}
          hide={true}
        />
      </>
    );

    expect(screen.getByTestId('v4-sleeve-btc').textContent).toContain('••••');
    expect(screen.getByTestId('v4-leverage-meter').textContent).toContain('••');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('未保护');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('••••');
  });
});
