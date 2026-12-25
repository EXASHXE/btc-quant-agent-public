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

  it('consumes live backend /v1/ops (portfolio_manifest + registered_manifests) and /v1/attribution (daily_portfolio_attribution + live_vs_shadow) without dead keys', () => {
    const ops: Snapshot = {
      ...baseEnvelope,
      portfolio_manifest: {
        abi_version: 'V4.0',
        strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
        strategy_version: '1.0.0',
        spec_sha256: 'a'.repeat(64),
        artifact_sha256: 'b'.repeat(64),
        observation_mode: 'SIMULATION',
        symbols: ['BTCUSDT', 'ETHUSDT', 'SOLUSDT'],
        target_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
        sleeve_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
        gross_leverage: '0.56',
        target_gross_leverage: '0.72',
        max_gross_leverage: '1.85',
        max_leg_leverage: '0.95',
        catastrophe_stop_status: 'EXCHANGE_PROTECTED',
        algo_sl_status: 'EXCHANGE_PROTECTED',
        active_stop_count: 2,
      },
      registered_manifests: [
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
          strategy_version: '1.0.0',
          spec_sha256: 'a'.repeat(64),
          observation_mode: 'SIMULATION',
        },
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
          strategy_version: '1.0.0',
          spec_sha256: 'c'.repeat(64),
          observation_mode: 'SHADOW_OBSERVATION',
        },
      ],
    };

    // (1) Full live backend /v1/attribution payload with canonical 4-way + live_vs_shadow
    const attributionFull: Snapshot = {
      ...baseEnvelope,
      components: {
        portfolio_four_way_attribution: {
          status: 'AVAILABLE',
          live_source: 'EXECUTION_WORKER',
          live_tier_usdt: '500',
          primary_reference_tier_usdt: '5000',
          shadow_tiers_summary: {
            '500': { latest_equity_usdt: '502.4' },
            '5000': { latest_equity_usdt: '5038.1' },
          },
          days: [
            {
              utc_day: 20454,
              utc_date: '2026-01-01',
              strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
              live_equity_usdt: '502.4',
              shadow_equity_usdt: '5038.1',
              signal_parity: { parity_ratio: '1', parity_pct: '100', return_diff_bps: '0', return_diff_usdt: '0' },
              min_notional_lot_gap: { return_diff_bps: '-24.5', return_diff_usdt: '-1.225' },
              slippage_and_fee_diff: { return_diff_bps: '-3.6', return_diff_usdt: '-0.18' },
              funding_and_restart_diff: { return_diff_bps: '0.4', return_diff_usdt: '0.02' },
              conservation_passed: true,
            },
          ],
        },
      },
      daily_portfolio_attribution: {
        status: 'AVAILABLE',
        live_source: 'EXECUTION_WORKER',
        live_tier_usdt: '500',
        primary_reference_tier_usdt: '5000',
        shadow_tiers_summary: {
          '500': { latest_equity_usdt: '502.4' },
          '5000': { latest_equity_usdt: '5038.1' },
        },
        days: [
          {
            utc_day: 20454,
            utc_date: '2026-01-01',
            strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
            live_equity_usdt: '502.4',
            shadow_equity_usdt: '5038.1',
            signal_parity: { parity_ratio: '1', parity_pct: '100', return_diff_bps: '0', return_diff_usdt: '0' },
            min_notional_lot_gap: { return_diff_bps: '-24.5', return_diff_usdt: '-1.225' },
            slippage_and_fee_diff: { return_diff_bps: '-3.6', return_diff_usdt: '-0.18' },
            funding_and_restart_diff: { return_diff_bps: '0.4', return_diff_usdt: '0.02' },
            conservation_passed: true,
          },
        ],
      },
      live_vs_shadow: {
        status: 'AVAILABLE',
        as_of_date: '2026-01-01',
        live_equity_usdt: '502.4',
        shadow_equity_usdt: '5038.1',
        signal_parity: '100',
        min_notional_lot_gap: '-1.225',
        slippage_and_fee_diff: '-0.18',
        funding_and_restart_diff: '0.02',
      },
    };

    const adaptedFull = adaptApi({ ops, attribution: attributionFull });
    expect(adaptedFull.ops.registered_manifests).toHaveLength(2);
    expect(adaptedFull.portfolio_v2).toEqual({
      strategy_id: 'SP2_DEFENSIVE_RB5_R1B_3M',
      strategy_version: '1.0.0',
      sleeve_weights: { BTCUSDT: '0.16', ETHUSDT: '0.32', SOLUSDT: '0.24' },
      gross_leverage: '0.56',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'EXCHANGE_PROTECTED',
    });
    expect(adaptedFull.live_vs_shadow).toEqual({
      as_of_date: '2026-01-01',
      live_equity_usdt: '502.4',
      shadow_equity_usdt: '5038.1',
      signal_parity: '100',
      min_notional_lot_gap: '-1.225',
      slippage_and_fee_diff: '-0.18',
      funding_and_restart_diff: '0.02',
      status: 'AVAILABLE',
    });

    // (2) Canonical-only fallback: daily_portfolio_attribution WITHOUT live_vs_shadow + ops WITHOUT portfolio_manifest
    const attributionCanonicalOnly: Snapshot = {
      ...baseEnvelope,
      components: {
        portfolio_four_way_attribution: attributionFull.daily_portfolio_attribution,
      },
      daily_portfolio_attribution: attributionFull.daily_portfolio_attribution,
    };
    const opsFallbackOnly: Snapshot = {
      ...baseEnvelope,
      registered_manifests: [
        {
          abi_version: 'V4.0',
          strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
          strategy_version: '1.0.0',
          observation_mode: 'SIMULATION',
          execution_profile: { max_gross_leverage: '1.85' },
          catastrophe_stop: { floor_pct: '0.15' },
        },
      ],
    };
    const adaptedFallback = adaptApi({ ops: opsFallbackOnly, attribution: attributionCanonicalOnly });
    expect(adaptedFallback.live_vs_shadow).toEqual(adaptedFull.live_vs_shadow);
    expect(adaptedFallback.portfolio_v2).toEqual({
      strategy_id: 'SP2_BALANCED_RB5_R1B_3M',
      strategy_version: '1.0.0',
      sleeve_weights: { BTCUSDT: '—', ETHUSDT: '—', SOLUSDT: '—' },
      gross_leverage: '—',
      max_gross_leverage: '1.85',
      catastrophe_stop_status: 'ARMED',
    });

    render(
      <>
        <PortfolioManifestCard portfolio={adaptedFull.portfolio_v2} hide={false} />
        <LiveVsShadowAttributionCard attribution={adaptedFull.live_vs_shadow} hide={false} />
      </>
    );
    expect(screen.getByTestId('v4-portfolio-panel').textContent).toContain('防守型 3M 五袖套组合');
    expect(screen.getByTestId('v4-sleeve-btc').textContent).toContain('16.0%');
    expect(screen.getByTestId('v4-catastrophe-stop-status').textContent).toBe('已保护');
    expect(screen.getByTestId('v4-attr-signal-parity').textContent).toContain('100%');
    expect(screen.getByTestId('v4-attr-lot-gap').textContent).toContain('-1.225 USDT');
  });
});
